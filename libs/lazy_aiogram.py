"""
Build aiogram's type validators on first use instead of all at import.

aiogram.types compiles a pydantic validator for each of its several hundred
types while it is imported. With pydantic 2.8 (the newest one ormar 0.20
allows) that takes about 380 MB, mostly for types the bot never meets.

Import this module before anything else imports aiogram.
"""
import logging
import sys

from pydantic import BaseModel

logger = logging.getLogger(__name__)


def _install() -> None:
    if "aiogram" in sys.modules:
        logger.warning("aiogram is already imported, its types were built eagerly")
        return

    original = BaseModel.__dict__["model_rebuild"]
    namespace: dict = {}

    def postpone(cls, *, _types_namespace=None, **kwargs):
        if _types_namespace is None or not cls.__module__.startswith("aiogram.types"):
            return original.__func__(cls, _types_namespace=_types_namespace, **kwargs)
        namespace.update(_types_namespace)
        return None

    BaseModel.model_rebuild = classmethod(postpone)
    try:
        import aiogram.types
    finally:
        BaseModel.model_rebuild = original

    from aiogram.methods.base import Response, TelegramMethod
    from aiogram.types.base import TelegramObject

    def rebuild(cls, *, force=False, raise_errors=True, _parent_namespace_depth=2, _types_namespace=None):
        # pydantic calls this by itself when an unbuilt model is first used
        names = {**vars(sys.modules[cls.__module__]), **namespace, **(_types_namespace or {})}
        return original.__func__(cls, force=force, raise_errors=raise_errors, _types_namespace=names)

    for base in (TelegramObject, TelegramMethod, Response):
        base.model_rebuild = classmethod(rebuild)


_install()
