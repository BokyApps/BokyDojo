"""Activate a signed-in user's preferred Person.locale when no language cookie is set."""

from __future__ import annotations

from django.conf import settings
from django.utils import translation


def supported_locale(raw: str | None) -> str | None:
    if not raw:
        return None
    allowed = {code.lower(): code for code, _label in settings.LANGUAGES}
    return allowed.get(raw.strip().lower())


class UserLocaleMiddleware:
    """Apply Person.locale for authenticated users without an explicit cookie override."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if settings.LANGUAGE_COOKIE_NAME not in request.COOKIES:
            user = getattr(request, "user", None)
            if user is not None and getattr(user, "is_authenticated", False):
                person = getattr(user, "person", None)
                code = supported_locale(getattr(person, "locale", None))
                if code and code != translation.get_language():
                    translation.activate(code)
                    request.LANGUAGE_CODE = translation.get_language()

        response = self.get_response(request)
        lang = translation.get_language()
        if lang and not response.has_header("Content-Language"):
            response["Content-Language"] = lang
        return response
