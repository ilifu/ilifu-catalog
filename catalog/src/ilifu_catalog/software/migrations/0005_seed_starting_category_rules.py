"""Seed a starting `CategoryRule` set for the seeded domains.

Every package lands in `Uncategorised` until an admin has rules to sort it
(see `categories.py` and the handoff README — domains cannot be inferred).
This migration is the "good starting point" the handoff asks for: an editable
table, not ground truth. **An admin is expected to edit this table** — add
missed packages, delete or narrow anything that misfires, retune priorities.
Nothing here is meant to be the final word.

Three principles shaped the rules below. The first two are conservative and
shaped the original table; the third arrived later, from an admin triaging a
real cluster scan.

1. **Distinctive, coined product names** (`wsclean`, `samtools`, `xgboost`, …)
   are plain `keyword` rules matched anywhere in `name + blurb` — they are
   about as safe as a substring match gets, and matching the blurb too means
   a package that name-drops a sibling tool (a "see also"-style mention)
   still lands somewhere sensible.
2. **Anything that is also an ordinary English/dictionary word or a bare
   language/tool name that could plausibly appear as an incidental blurb
   mention** (`casa`, `blast`, `boost`, `ray`, `python`, `git`, `nano`, …) is
   a `regex` rule anchored to the *start* of the haystack — `^word\\b`. Since
   `categories._searchable_text` builds the haystack as
   `f'{package_name} {blurb}'`, anchoring to `^` means the match can only ever
   be the package's own name (optionally followed by a separator, e.g.
   `python-casacore`), never a passing mention inside somebody else's blurb
   ("requires Python 3.9", "on-screen", "a black hole singularity"). This is
   also what stops `^nano\\b` (the text editor) from swallowing the Oxford
   Nanopore tools `nanoplot`/`nanofilt`/`nanopolish` — those have no boundary
   between "nano" and what follows, so the anchor lets both live in the same
   table without colliding.
3. **A pinned override per package**, in `HAND_TRIAGE_RULES_BY_DOMAIN_SLUG`.
   Each entry was written by the catalog screen's `categorise as` control
   against a real cluster scan, one package at a time, and they are seeded so
   a fresh database reproduces the categorisation an admin actually arrived
   at instead of starting again from 55 packages in Uncategorised. They are
   kept in their own block, at their own priority, because a pin generalises
   to nothing — folding them into the two tables above would make those look
   like they cover far more than they do.

   This is also where two of the names declined below reappear: `star` and
   `go` are pinned by hand precisely because an exact match is the only safe
   way to place a name that ambiguous. The declines still stand as advice
   about *rules*; they were never advice about leaving a package unsorted.

Where a name was judged too ambiguous for either technique to save it
(`star`, `diamond`-adjacent acronyms like `vep`/`gdb`/`idg`, `make`,
`parallel`, `ninja`, bare `go`, `muscle`-shaped words that turned out fine
once anchored but `trinity`/`velvet`/`diamond` were re-checked case by case),
no *rule* was written for it rather than risk a confident wrong answer — see
the migration's module docstring companion notes in the recategorise
command's tests, and the task's own report, for the full list of declines and
the reasoning behind each. Several of those packages are nonetheless placed
now, by principle 3: declining to generalise a name is not the same as
declining to file the package.

Priorities are banded by domain purely for readability (radio astronomy
100s, bioinformatics 200s, languages & compilers 300s, ML & data science
400s, workflow & utilities 500s) and to guarantee one real ordering
requirement: `python-casacore` must resolve to Radio astronomy, so
`casacore`'s rule (100s) has to be checked before the anchored `^python\\b`
rule (300s) — `resolve_domain` takes the first match in ascending-priority
order. Anchoring already makes most other cross-domain collisions
impossible regardless of band order; the bands are kept anyway for a human
skimming the admin table to make sense of it.

The pins sit at `HAND_TRIAGE_PRIORITY` (50) — below every domain band, so a
pin beats the broad rule it was written to correct, and above
`categories.OVERRIDE_RULE_PRIORITY` (0), so an admin clicking `categorise as`
today still overrules anything shipped here. A pin is a default, not a
verdict.

Idempotent via `get_or_create` keyed on `(pattern, rule_type, domain)`,
matching the style of `0003_seed_default_domains`. The reverse migration
deletes exactly the rows this migration would have created, so it is safe
next to an admin's own hand-added rules.
"""

from __future__ import annotations

from django.db import migrations

from ilifu_catalog.software.categories import HAND_TRIAGE_PRIORITY
from ilifu_catalog.software.models import DEFAULT_DOMAINS

KEYWORD = 'keyword'
REGEX = 'regex'


_DOMAIN_SLUGS = dict(DEFAULT_DOMAINS)  # {name: slug}, e.g. {'Radio astronomy': 'radio-astronomy'}

# (priority, pattern, rule_type) per domain. See the module docstring for the
# keyword-vs-anchored-regex methodology and for the ambiguous names declined
# outright (star, diamond-shaped 3-letter acronyms, make, parallel, ninja, go).
RADIO_ASTRONOMY_RULES: tuple[tuple[int, str, str], ...] = (
    (100, r'^casa\b', REGEX),  # anchored: "casa" alone collides with e.g. "casadi" mid-word
    (101, 'casacore', KEYWORD),
    (102, 'carta', KEYWORD),
    (103, 'wsclean', KEYWORD),
    (104, 'aoflagger', KEYWORD),
    (105, 'tricolour', KEYWORD),
    (106, 'ddfacet', KEYWORD),
    (107, 'killms', KEYWORD),
    (108, r'^cubical\b', REGEX),  # "cubical" is also an ordinary English word
    (109, 'montblanc', KEYWORD),
    (110, 'africanus', KEYWORD),
    (111, 'meqtrees', KEYWORD),
    (112, 'stimela', KEYWORD),
    (113, 'caracal', KEYWORD),
    (114, 'meerkathi', KEYWORD),
    (115, 'sagecal', KEYWORD),
    (116, 'losoto', KEYWORD),
    (117, 'prefactor', KEYWORD),
    (118, 'everybeam', KEYWORD),
    (119, 'dysco', KEYWORD),
    (120, r'^presto\b', REGEX),  # "presto" is also an ordinary English/musical word
    (121, 'psrchive', KEYWORD),
    (122, 'tempo2', KEYWORD),
    (123, 'dspsr', KEYWORD),
    (124, r'^sigproc\b', REGEX),  # "signal processing" abbreviation used well beyond radio astro
    (125, 'yandasoft', KEYWORD),
    (126, 'askapsoft', KEYWORD),
    (127, r'^obit\b', REGEX),  # "obit" is also an ordinary English word
    (128, 'miriad', KEYWORD),
    (129, 'difmap', KEYWORD),
    (130, 'pybdsf', KEYWORD),
    (131, 'pybdsm', KEYWORD),
    (132, 'radiopadre', KEYWORD),
    (133, 'ragavi', KEYWORD),
    (134, 'shadems', KEYWORD),
    (135, 'breizorro', KEYWORD),
    (136, 'owlcat', KEYWORD),
    # MeerKAT/SKA "kat*" naming convention (katdal, katpoint, katsdpimager, …).
    # Anchored to the start of the name, not just "contains kat", so it never
    # fires on an unrelated word that happens to include "kat" mid-string.
    (137, r'^kat[a-z]', REGEX),
    (138, 'radio interferomet', REGEX),  # blurb phrase: interferometry/interferometric
)

BIOINFORMATICS_RULES: tuple[tuple[int, str, str], ...] = (
    (200, 'samtools', KEYWORD),
    (201, 'bcftools', KEYWORD),
    (202, 'htslib', KEYWORD),
    (203, 'vcftools', KEYWORD),
    (204, 'bedtools', KEYWORD),
    (205, 'deeptools', KEYWORD),
    (206, 'seqtk', KEYWORD),
    (207, 'seqkit', KEYWORD),
    (208, r'^blast\b', REGEX),  # "blast" is also an ordinary English word (accepted trade-off,
    # see the report — the canonical bioinformatics tool name was judged worth the residual risk)
    (209, 'ncbi-blast', KEYWORD),
    (210, 'bwa', KEYWORD),
    (211, 'bowtie2', KEYWORD),
    (212, 'bowtie', KEYWORD),
    (213, 'hisat2', KEYWORD),
    (214, r'^salmon\b', REGEX),  # "salmon" is also a fish
    (215, 'kallisto', KEYWORD),
    (216, 'minimap2', KEYWORD),
    (217, 'gatk', KEYWORD),
    (218, r'^picard\b', REGEX),  # "picard" is also a surname
    (219, 'freebayes', KEYWORD),
    (220, 'delly', KEYWORD),
    (221, r'^manta\b', REGEX),  # "manta" is also a ray / car model
    (222, 'strelka2', KEYWORD),
    (223, 'varscan', KEYWORD),
    (224, 'mutect2', KEYWORD),
    (225, 'snpeff', KEYWORD),
    (226, 'mafft', KEYWORD),
    (227, 'clustalo', KEYWORD),
    (228, 'clustalw', KEYWORD),
    (229, 't-coffee', KEYWORD),
    (230, 'raxml', KEYWORD),
    (231, 'iqtree', KEYWORD),
    (232, 'mrbayes', KEYWORD),
    (233, 'beast2', KEYWORD),
    (234, r'^augustus\b', REGEX),  # "Augustus" is also a proper name
    (235, 'maker2', KEYWORD),
    (236, 'busco', KEYWORD),
    (237, 'quast', KEYWORD),
    (238, 'checkm', KEYWORD),
    (239, 'canu', KEYWORD),
    (240, 'flye', KEYWORD),
    (241, 'unicycler', KEYWORD),
    (242, r'^abyss\b', REGEX),  # "abyss" is also an ordinary English word
    (243, r'^spades\b', REGEX),  # "spades" is also an ordinary English word
    (244, 'trimmomatic', KEYWORD),
    (245, 'fastqc', KEYWORD),
    (246, 'multiqc', KEYWORD),
    (247, 'cutadapt', KEYWORD),
    (248, 'plink2', KEYWORD),
    (249, 'plink', KEYWORD),
    (250, 'htseq', KEYWORD),
    (251, 'subread', KEYWORD),
    (252, 'featurecounts', KEYWORD),
    (253, 'gffread', KEYWORD),
    (254, r'^guppy\b', REGEX),  # "guppy" is also a fish
    (255, r'^dorado\b', REGEX),  # "dorado" is also an ordinary Spanish word
    (256, r'^seurat\b', REGEX),  # "Seurat" is also a painter's surname
    (257, 'cellranger', KEYWORD),
    (258, 'scanpy', KEYWORD),
    (259, 'samblaster', KEYWORD),
    (260, 'sambamba', KEYWORD),
    (261, 'bbmap', KEYWORD),
    (262, 'bbduk', KEYWORD),
    (263, 'nextflow', KEYWORD),  # follows the design's own sample data: nextflow -> Bioinformatics
    (264, r'^diamond\b', REGEX),  # "diamond" is also a gemstone/shape
    (265, r'^trinity\b', REGEX),  # "Trinity" is also a common proper noun
    (266, r'^velvet\b', REGEX),  # "velvet" is also a fabric
    (267, r'^muscle\b', REGEX),  # "muscle" is also an ordinary English word
    (268, 'nanoplot', KEYWORD),  # Oxford Nanopore QC — no boundary after "nano", so this never
    (269, 'nanofilt', KEYWORD),  # collides with workflow-utilities' anchored "^nano\\b" (the
    (270, 'nanopolish', KEYWORD),  # text editor), which requires a boundary right after "nano"
    (271, 'sequence alignment', REGEX),  # blurb phrase
    (272, 'variant calling', REGEX),  # blurb phrase
    (273, 'genome assembl', REGEX),  # blurb phrase: assembly/assembler
)

LANGUAGES_COMPILERS_RULES: tuple[tuple[int, str, str], ...] = (
    (300, 'gcc', KEYWORD),
    (301, 'g++', KEYWORD),
    (302, 'llvm', KEYWORD),
    (303, 'clang', KEYWORD),
    (304, 'julia', KEYWORD),
    (305, r'^rust\b', REGEX),  # "rust" is also an ordinary English word (corrosion)
    (306, 'golang', KEYWORD),
    (307, 'openmpi', KEYWORD),
    (308, 'mpich', KEYWORD),
    (309, 'intel-oneapi', KEYWORD),
    (310, 'intel-mpi', KEYWORD),
    # NOTE: anchored, not a bare keyword. `cmake`, `cuda` and `conda` are
    # dependency names that routinely appear in *other* packages' blurbs
    # ("built with cmake", "CUDA-enabled build", "install from conda-forge").
    # Unanchored they sit in the 300 band and therefore outrank every rule in
    # the 400/500 bands, so a CUDA-accelerated ML package landed in Languages
    # & compilers. Principle 2 in the module docstring, applied where it was
    # missed.
    (311, r'^cmake\b', REGEX),
    (312, 'autoconf', KEYWORD),
    (313, 'automake', KEYWORD),
    (314, 'libtool', KEYWORD),
    (315, 'ninja-build', KEYWORD),
    (316, 'openjdk', KEYWORD),
    (317, 'nodejs', KEYWORD),
    (318, 'npm', KEYWORD),
    (319, 'typescript', KEYWORD),
    (320, 'perl', KEYWORD),
    (321, r'^cuda\b', REGEX),  # see the NOTE on `cmake` above
    (322, 'nvhpc', KEYWORD),
    (323, 'cudatoolkit', KEYWORD),
    (324, 'openblas', KEYWORD),
    (325, 'lapack', KEYWORD),
    (326, 'fftw', KEYWORD),
    (327, 'hdf5', KEYWORD),
    (328, 'netcdf', KEYWORD),
    (329, r'^boost\b', REGEX),  # anchored: mid-word this also stops "gradient boosting" and
    # "xgboost" (which contains "boost" with no boundary before it) from matching
    (330, 'gmp', KEYWORD),
    (331, 'mpfr', KEYWORD),
    (332, 'maven', KEYWORD),
    (333, 'gradle', KEYWORD),
    (334, 'anaconda', KEYWORD),
    (335, 'miniconda', KEYWORD),
    (336, 'mamba', KEYWORD),
    (337, r'^conda\b', REGEX),  # see the NOTE on `cmake` above
    (338, r'^r\b', REGEX),  # bare "R" the language; anchored so a blurb saying
    # "available as an R package" never fires this on an unrelated tool
    (339, r'^python\b', REGEX),  # anchored for the same reason: "requires Python 3.10" is a
    # blurb line on countless unrelated packages
    (340, r'^java\b', REGEX),  # anchored; doesn't match "javascript" either (no boundary)
    (341, r'^ruby\b', REGEX),  # anchored: "ruby" is also a gemstone/colour
)

ML_DATA_SCIENCE_RULES: tuple[tuple[int, str, str], ...] = (
    (400, 'pytorch', KEYWORD),
    (401, 'tensorflow', KEYWORD),
    (402, 'keras', KEYWORD),
    (403, 'scikit-learn', KEYWORD),
    (404, 'sklearn', KEYWORD),
    (405, 'numpy', KEYWORD),
    (406, 'scipy', KEYWORD),
    (407, 'pandas', KEYWORD),
    (408, 'matplotlib', KEYWORD),
    (409, 'seaborn', KEYWORD),
    (410, 'xgboost', KEYWORD),
    (411, 'lightgbm', KEYWORD),
    (412, 'catboost', KEYWORD),
    (413, 'dask', KEYWORD),
    (414, 'horovod', KEYWORD),
    (415, 'mlflow', KEYWORD),
    (416, 'opencv', KEYWORD),
    (417, 'pyspark', KEYWORD),
    (418, r'^ray\b', REGEX),  # anchored: unanchored "ray" matches inside "x-ray" (boundary
    # exists either side of the hyphen)
    (419, r'^jax\b', REGEX),  # short name, anchored out of caution
    (420, 'numba', KEYWORD),
    (421, r'^rapids\b', REGEX),  # "rapids" is also an ordinary English word
    (422, 'cudf', KEYWORD),
    (423, 'cuml', KEYWORD),
    (424, 'optuna', KEYWORD),
    (425, 'wandb', KEYWORD),
    (426, 'huggingface', KEYWORD),
    (427, r'^transformers\b', REGEX),  # "transformers" is also an electrical-engineering term
    (428, 'spacy', KEYWORD),
    (429, 'nltk', KEYWORD),
    (430, 'gensim', KEYWORD),
    (431, 'statsmodels', KEYWORD),
    (432, 'jupyterlab', KEYWORD),
    (433, 'jupyterhub', KEYWORD),
    (434, 'jupyter', KEYWORD),
    (435, 'ipython', KEYWORD),
)

WORKFLOW_UTILITIES_RULES: tuple[tuple[int, str, str], ...] = (
    (500, 'rclone', KEYWORD),
    (501, 'rsync', KEYWORD),
    (502, 'wget', KEYWORD),
    (503, r'^curl\b', REGEX),  # "curl" is also an ordinary English word
    (504, 'tmux', KEYWORD),
    (505, r'^screen\b', REGEX),  # "screen" is an extremely common word in unrelated blurbs
    (506, 'byobu', KEYWORD),
    (507, 'htop', KEYWORD),
    (508, r'^singularity\b', REGEX),  # also a physics term (black-hole singularity) —
    # a real risk of colliding with a radio-astronomy blurb
    (509, 'apptainer', KEYWORD),
    (510, 'slurm', KEYWORD),
    (511, 'awscli', KEYWORD),
    (512, 'gcloud', KEYWORD),
    (513, 'globus', KEYWORD),
    (514, 'datalad', KEYWORD),
    (515, 'pandoc', KEYWORD),
    (516, 'texlive', KEYWORD),
    (517, 'graphviz', KEYWORD),
    (518, 'gnuplot', KEYWORD),
    (519, 'imagemagick', KEYWORD),
    (520, 'ffmpeg', KEYWORD),
    (521, r'^jq\b', REGEX),  # very short, anchored out of caution
    (522, 'sqlite', KEYWORD),
    (523, 'openssh', KEYWORD),
    (524, 'neovim', KEYWORD),
    (525, r'^vim\b', REGEX),  # "vim" is also an ordinary English word (vigour)
    (526, r'^nano\b', REGEX),  # anchored — see the Oxford Nanopore note above
    (527, 'emacs', KEYWORD),
    (528, 'zsh', KEYWORD),
    (529, r'^tar\b', REGEX),  # unanchored "tar" matches inside "start"
    (530, 'unzip', KEYWORD),
    (531, 'pigz', KEYWORD),
    (532, 'zstd', KEYWORD),
    (533, 'aria2', KEYWORD),
    (534, 'lftp', KEYWORD),
    (535, r'^subversion\b', REGEX),  # "subversion" is also an ordinary English word
    (536, 'doxygen', KEYWORD),
    (537, 'valgrind', KEYWORD),
    (538, 'gmake', KEYWORD),
    (539, 'snakemake', KEYWORD),
    (540, 'lmod', KEYWORD),
    (541, 'environment-modules', KEYWORD),
    (542, 'restic', KEYWORD),
    (543, 'borgbackup', KEYWORD),
    (544, r'^git\b', REGEX),  # anchored: unanchored "git" matches inside "digit"/"digital"
)

#: Hand triage, kept verbatim: one rule pinning one package to one domain.
#:
#: Every entry here was written by the catalog screen's `categorise as`
#: control against a real cluster scan, which is why the shape is uniform —
#: `^{re.escape(name)}(?: |$)` at `OVERRIDE_RULE_PRIORITY`, exactly what
#: `categories.override_pattern` produces. They are seeded so a fresh
#: database reproduces the categorisation an admin actually arrived at
#: instead of starting again from 55 packages in Uncategorised.
#:
#: These are deliberately *not* folded into the banded tables above. A pin is
#: triage, not a better rule: it says "this package, that domain" and
#: generalises to nothing. Keeping them in their own block is what stops the
#: two above from looking like they cover more than they do — and two names
#: the module docstring records as declined outright, `star` and `go`, appear
#: here precisely because an exact pin is the only safe way to place them.
#:
#: Rule type and priority are uniform, so only the pattern is stored.
HAND_TRIAGE_RULES_BY_DOMAIN_SLUG: dict[str, tuple[str, ...]] = {
    'radio-astronomy': (
        r'^calceph(?: |$)',
        r'^cfitsio(?: |$)',
    ),
    'bioinformatics': (
        r'^bamtools(?: |$)',
        r'^bismark(?: |$)',
        r'^chopper(?: |$)',
        r'^cnvpytor(?: |$)',
        r'^exomiser(?: |$)',
        r'^expansionhunter(?: |$)',
        r'^gemma(?: |$)',
        r'^gfastats(?: |$)',
        r'^glimpse(?: |$)',
        r'^hapgen2(?: |$)',
        r'^hifiasm(?: |$)',
        r'^htstream(?: |$)',
        r'^impg(?: |$)',
        r'^impute5(?: |$)',
        r'^mdanalysis(?: |$)',
        r'^merqury(?: |$)',
        r'^meryl(?: |$)',
        r'^nanocomp(?: |$)',
        r'^nanostat(?: |$)',
        r'^panacus(?: |$)',
        r'^panpatch(?: |$)',
        r'^pggb(?: |$)',
        r'^porechop(?: |$)',
        r'^reviewer(?: |$)',
        r'^rfmix(?: |$)',
        r'^RSEM(?: |$)',
        r'^seqwish(?: |$)',
        r'^smoothxg(?: |$)',
        r'^snvstory(?: |$)',
        r'^spectronaut(?: |$)',
        r'^star(?: |$)',
        r'^trimgalore(?: |$)',
        r'^vcfbub(?: |$)',
        r'^vg(?: |$)',
        r'^wfmash(?: |$)',
        r'^whatshap(?: |$)',
        r'^yacrd(?: |$)',
    ),
    'languages-compilers': (
        r'^dotnet(?: |$)',
        r'^go(?: |$)',
        r'^intel(?: |$)',
        r'^libgsl(?: |$)',
        r'^rustup(?: |$)',
    ),
    'system': (
        r'^fribidi(?: |$)',
        r'^gettext(?: |$)',
        r'^gfaffix(?: |$)',
        r'^gocryptfs(?: |$)',
        r'^harfbuzz(?: |$)',
        r'^hwloc(?: |$)',
        r'^jemalloc(?: |$)',
        r'^pmix(?: |$)',
        r'^squashfuse(?: |$)',
    ),
    'workflow-utilities': (
        r'^cromwell(?: |$)',
        r'^miniwdl(?: |$)',
    ),
}


SEED_RULES_BY_DOMAIN: dict[str, tuple[tuple[int, str, str], ...]] = {
    'Radio astronomy': RADIO_ASTRONOMY_RULES,
    'Bioinformatics': BIOINFORMATICS_RULES,
    'Languages & compilers': LANGUAGES_COMPILERS_RULES,
    'ML & data science': ML_DATA_SCIENCE_RULES,
    'Workflow & utilities': WORKFLOW_UTILITIES_RULES,
}


def seed_starting_category_rules(apps: object, schema_editor: object) -> None:
    Domain = apps.get_model('software', 'Domain')  # type: ignore[attr-defined]
    CategoryRule = apps.get_model('software', 'CategoryRule')  # type: ignore[attr-defined]

    for domain_name, rules in SEED_RULES_BY_DOMAIN.items():
        domain = Domain.objects.get(slug=_DOMAIN_SLUGS[domain_name])
        for priority, pattern, rule_type in rules:
            CategoryRule.objects.get_or_create(
                pattern=pattern,
                rule_type=rule_type,
                domain=domain,
                defaults={'priority': priority},
            )

    for domain_slug, patterns in HAND_TRIAGE_RULES_BY_DOMAIN_SLUG.items():
        domain = Domain.objects.get(slug=domain_slug)
        for pattern in patterns:
            CategoryRule.objects.get_or_create(
                pattern=pattern,
                rule_type=REGEX,
                domain=domain,
                defaults={'priority': HAND_TRIAGE_PRIORITY},
            )


def remove_starting_category_rules(apps: object, schema_editor: object) -> None:
    CategoryRule = apps.get_model('software', 'CategoryRule')  # type: ignore[attr-defined]

    for domain_name, rules in SEED_RULES_BY_DOMAIN.items():
        domain_slug = _DOMAIN_SLUGS[domain_name]
        for _priority, pattern, rule_type in rules:
            CategoryRule.objects.filter(
                pattern=pattern, rule_type=rule_type, domain__slug=domain_slug
            ).delete()

    for domain_slug, patterns in HAND_TRIAGE_RULES_BY_DOMAIN_SLUG.items():
        for pattern in patterns:
            CategoryRule.objects.filter(
                pattern=pattern, rule_type=REGEX, domain__slug=domain_slug
            ).delete()


class Migration(migrations.Migration):
    dependencies = [
        ('software', '0004_search_vectors'),
    ]

    operations = [
        migrations.RunPython(seed_starting_category_rules, remove_starting_category_rules),
    ]
