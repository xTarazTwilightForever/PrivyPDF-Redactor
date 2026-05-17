#!/usr/bin/env python3
"""Desktop launcher for PrivyPDF Redactor.

Copyright 2025 Nikita Alimbayev

Licensed under the Apache License, Version 2.0. See LICENSE for details.
"""

from privypdf_redactor import run_web_gui


if __name__ == "__main__":
    raise SystemExit(run_web_gui())
