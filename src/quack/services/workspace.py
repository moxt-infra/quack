#!/usr/bin/env python3

from __future__ import annotations

import threading

# Builds and cache restores write into the shared workspace, and targets do not declare every file they touch
# (tool caches, build info, package installs). Every workspace write therefore runs one at a time; only remote
# cache lookups, downloads and uploads run concurrently.
WORKSPACE_WRITE_LOCK = threading.Lock()
