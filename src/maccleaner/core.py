#!/usr/bin/env python3
from __future__ import annotations

import argparse
import errno
import glob
import hashlib
import json
import os
import plistlib
import re
import shutil
import subprocess
import tempfile
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

from .core_models import (  # noqa: F401
    COMMAND_TIMEOUT_SECONDS, CleanupTarget, CommandRunner, CommandTimeoutResult, DEFAULT_PUBLIC_ROOTS, DEFAULT_SYSTEM_ROOTS, ExplicitPlanRequiredError, HIGH_RISK_VALUES, MAX_HASH_BYTES, PROFILES, PROTECTIONS, PlanItem, ProbeFacts, ROLLBACK_STRATEGIES, SMALL_TEXT_BACKUP_BYTES, SOURCE_LAYERS, ScanCache, StorageContext, StorageReport, TEXT_BACKUP_SUFFIXES, TRACE_MAX_FILE_BYTES, TRACE_SKIP_DIRS, TRACE_TEXT_SUFFIXES, TargetScan, TraceFinding, TraceReport, _access_blocker, _accounted_size, _allocated_bytes, _cleanup_tree, _compact_trace_text, _denied_reason, _effective_cutoff_seconds, _find_matching_children, _find_non_owner_paths, _first_protected_session_path, _glob_matches, _glob_stats, _is_probably_text_file, _is_relative_to, _iter_trace_files, _match_text, _matches_name, _normalize_trace_text, _protected_session_reason, _read_bundle_id, _read_container_bundle_id, _read_match, _safe_relpath, _sha256_for_file, _shallow_children, _trace_needles, _validate_materialized_output_path, _validated_choice, cleanup_stamp, command_env, expand_path, expand_patterns, file_older_than, human_bytes, move_to_trash, now_iso, plan_item_to_dict, public_display_path, public_note, public_text, remove_path, report_public_roots, tree_stats, unique_trash_path, walk_files,
)

from .core_audit import AuditMixin
from .core_cleanup import CleanupMixin


class StorageManager(AuditMixin, CleanupMixin):
    def __init__(self, context: StorageContext, runner: CommandRunner | None = None) -> None:
        self.context = context
        self.runner = runner or CommandRunner()
        self.cache = ScanCache(
            state_root=context.state_root,
            ttl_seconds=context.cache_ttl_seconds,
        )
        # 协作式取消（2026-10-22）：执行循环每处理一个 target 前问一次。
        self.should_stop: Callable[[], bool] | None = None
        # 没给「完全磁盘访问权限」时，这些前缀下的目标**一律不碰**：
        # 碰一下 macOS 就弹一次授权框（2026-10-23 用户反馈"点清理还是连续弹"）。
        self.skip_protected_paths: tuple[str, ...] = ()
        self.cancelled = False
        self._validate_static_context()


    def _validate_static_context(self) -> None:
        if self.context.days_to_keep < 0:
            raise ValueError("days_to_keep must be >= 0")
        if self.context.profile not in PROFILES:
            raise ValueError(f"profile must be one of: {', '.join(sorted(PROFILES))}")
        _validate_materialized_output_path(self.context.receipt_dir, "receipt_dir")
        _validate_materialized_output_path(self.context.backup_dir, "backup_dir")
        _validate_materialized_output_path(self.context.state_root, "state_root")


    def _validate_runtime_context(self) -> None:
        if not self.context.root.exists():
            raise FileNotFoundError(f"root not found: {self.context.root}")
        if not self.context.root.is_dir():
            raise FileNotFoundError(f"root is not a directory: {self.context.root}")
        if not self.context.home.exists():
            raise FileNotFoundError(f"home not found: {self.context.home}")
