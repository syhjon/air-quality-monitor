"""Identify the model implementation and its tested compatibility baseline."""

import hashlib
from pathlib import Path


def source_modules(source):
    return tuple(sorted(path.relative_to(source.parent).as_posix()
                        for path in source.parent.rglob('*.py') if path != source))


SOURCE = Path(__file__).with_name('app.py').resolve()
APP_MODULES = source_modules(SOURCE)


# V2.0 RC4: local model registry and immutable prospective prediction ledger.
# A retrospective pass is an experimental deployment gate, not scientific certification.
def _model_code_sha(source):
    # Only the verified, behavior-equivalent build retains the previous model ID.
    digest = hashlib.sha256()
    for path in (source, *(source.parent / name for name in source_modules(source))):
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    build = digest.hexdigest()
    compatibility = source.with_name('aq_rc11_compat.sha256')
    if compatibility.is_file() and build == compatibility.read_text(encoding='ascii').strip():
        return '3d00aeae58022b7f22ab97f51f1de89049794bb1a3af320681e930b6bd5140ba'
    return build


RC4_CODE_SHA = _model_code_sha(SOURCE)
