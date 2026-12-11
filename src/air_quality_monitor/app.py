"""Public entry point and compatibility surface for the local application."""

import sys

from .composition import Handler, main
from .legacy_exports import install_exports

if __name__ == '__main__':
    main()
else:
    install_exports(sys.modules[__name__])
