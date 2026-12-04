"""__main__.py — entry point for 'python3 -m kpb' (kpatch-build)

Author: Vladyslav V. Prodan
Contact: github.com/click0
Phone: +38(099)6053340
Version: 0.1.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import sys

from .cli import main

sys.exit(main())
