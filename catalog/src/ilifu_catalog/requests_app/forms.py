"""Server-side validation for the request form.

`oss_confirmed` is the licence gate's actual enforcement point (see the
handoff README's "Open-source confirmation checkbox" and CLAUDE.md's
"Licence gating is a product rule, not a nicety" — the milestone brief calls
this out explicitly: "a disabled attribute is a hint, not a control").
Declaring it `required=True` — Django's own default for `BooleanField` — is
sufficient on its own: an unticked HTML checkbox submits *no value at all*
for its name, so `is_valid()` already fails before any view code runs, with
no branch to remember. The template's disabled `Submit request` button is
the UI half of the same rule, not a substitute for this one; see
`test_should_reject_the_request_when_the_licence_checkbox_is_not_ticked` in
`test_request_form.py`, which posts a payload with the box unchecked and
without ever rendering the template at all.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django import forms
from django.urls import reverse

from .models import SoftwareRequest

#: Debounce the live catalogue check waits out before firing, per the
#: handoff ("debounce ~250ms in production").
NAME_CHECK_DEBOUNCE_MS = 250

# `forms.ModelForm` is generic *for mypy's benefit only* (django-stubs), not
# at runtime — `forms.ModelForm[SoftwareRequest]` raises `TypeError: 'ModelForm'
# is not subscriptable` the moment Django actually imports this module, since
# the real class carries no `__class_getitem__`. Subscripting only under
# `TYPE_CHECKING` gets mypy's precise `save()` return type without ever
# executing the subscript at import time.
if TYPE_CHECKING:
    _SoftwareRequestModelForm = forms.ModelForm[SoftwareRequest]
else:
    _SoftwareRequestModelForm = forms.ModelForm


class SoftwareRequestForm(_SoftwareRequestModelForm):
    """The request form: every field the handoff's "Request software" section lists.

    `oss_confirmed` is declared here, not on `SoftwareRequest`, because it
    is a submission-time gate on the request being created at all — see
    that model's module docstring — not a fact worth persisting about it.
    """

    oss_confirmed = forms.BooleanField(
        required=True,
        error_messages={
            'required': 'Confirm this software is free and openly licensed before submitting.'
        },
        widget=forms.CheckboxInput(attrs={'class': 'request-oss__box', 'x-model': 'ossConfirmed'}),
    )

    class Meta:
        model = SoftwareRequest
        fields = ['name', 'version', 'licence', 'source_url', 'delivery_pref', 'justification']
        widgets = {
            'name': forms.TextInput(
                attrs={
                    'id': 'request-name',
                    'class': 'request-input',
                    'placeholder': 'e.g. bwa-meth',
                    'autocomplete': 'off',
                }
            ),
            'version': forms.TextInput(
                attrs={'class': 'request-input', 'placeholder': 'e.g. 0.2.7 or latest'}
            ),
            'licence': forms.Select(attrs={'class': 'request-input'}),
            'source_url': forms.TextInput(
                attrs={
                    'class': 'request-input',
                    'placeholder': (
                        'https://github.com/… · conda package · docker://… · release tarball URL'
                    ),
                }
            ),
            'delivery_pref': forms.RadioSelect,
            'justification': forms.Textarea(
                attrs={
                    'class': 'request-input request-textarea',
                    'placeholder': (
                        'Project, research group, and roughly how many people will use it.'
                    ),
                    'rows': 4,
                }
            ),
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Set here, not as a static widget attribute above: `reverse()`
        # needs the URL resolver loaded, which is not guaranteed yet at
        # class-body evaluation time (this module can be imported while
        # `ilifu_catalog.urls` itself is still being built), but always is
        # by the time a form instance is actually constructed inside a view.
        self.fields['name'].widget.attrs.update(
            {
                'hx-get': reverse('software_request_name_check'),
                'hx-trigger': f'input changed delay:{NAME_CHECK_DEBOUNCE_MS}ms, load',
                'hx-target': '#request-name-check',
                'hx-swap': 'innerHTML',
            }
        )
