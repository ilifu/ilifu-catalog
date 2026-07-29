#!/bin/sh
# Shared entrypoint for the web, worker and beat containers of the ilifu
# Software Catalog. All three services build from docker/django.Dockerfile
# and start via this script, so it must be safe to run concurrently:
#
#   1. wait for Postgres to accept connections
#   2. run `manage.py migrate`, serialised across containers with a
#      Postgres advisory lock so web/worker/beat starting at the same time
#      cannot race to apply the same migration twice
#   3. run `collectstatic --noinput` when not running with DEBUG on
#   4. exec the command compose actually asked for (runserver, celery
#      worker, celery beat, ...)
set -eu

readonly migration_lock_key=837161

wait_for_postgres() {
    attempt=1
    max_attempts=60

    while ! python -c "
import os
import sys

import psycopg

try:
    psycopg.connect(os.environ['DATABASE_URL'], connect_timeout=3).close()
except Exception as error:
    sys.stderr.write(f'entrypoint: postgres not ready yet ({error})\n')
    sys.exit(1)
"; do
        if [ "$attempt" -ge "$max_attempts" ]; then
            echo "entrypoint: postgres did not become ready after $max_attempts attempts" >&2
            exit 1
        fi
        echo "entrypoint: waiting for postgres (attempt $attempt/$max_attempts)..."
        attempt=$((attempt + 1))
        sleep 1
    done
    echo "entrypoint: postgres is accepting connections"
}

run_migrations() {
    # A session-level advisory lock is held for the lifetime of this
    # connection, guarding the migrate call, then released explicitly. If
    # web, worker and beat all start at once, only one of them actually
    # runs `migrate` at a time; the others block here until it is done and
    # then find there is nothing left to migrate.
    python - <<PY
import os
import subprocess
import sys

import psycopg

lock_key = $migration_lock_key

with psycopg.connect(os.environ['DATABASE_URL'], autocommit=True) as connection:
    with connection.cursor() as cursor:
        print('entrypoint: waiting for migration lock...', flush=True)
        cursor.execute('SELECT pg_advisory_lock(%s)', (lock_key,))
        print('entrypoint: running migrations...', flush=True)
        try:
            subprocess.run(
                [sys.executable, 'manage.py', 'migrate', '--noinput'],
                check=True,
            )
        finally:
            cursor.execute('SELECT pg_advisory_unlock(%s)', (lock_key,))
PY
}

wait_for_postgres
run_migrations

if [ "${DJANGO_DEBUG:-0}" != "1" ]; then
    echo "entrypoint: running collectstatic"
    python manage.py collectstatic --noinput
fi

exec "$@"
