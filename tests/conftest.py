from __future__ import annotations

import os
import tempfile


_config_dir = tempfile.TemporaryDirectory(prefix="sqlit-querypie-tests-")
os.environ["SQLIT_CONFIG_DIR"] = _config_dir.name
