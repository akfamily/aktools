# -*- coding:utf-8 -*-
# !/usr/bin/env python
"""
Date: 2026/11/15 20:00
Desc: 数据落盘测试：save_data 把完整数据写成 CSV，供 AKQuant 等程序读取
"""

import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd

from aktools.core import storage

DF = pd.DataFrame(
    {
        "date": pd.to_datetime(["2024-10-08", "2024-10-09"]),
        "open": [1771.63, 1576.85],
        "名称": ["贵州茅台", "贵州茅台"],
    }
)


def _env(tmp_path):
    return {storage.DATA_DIR_ENV: str(tmp_path / "data")}


def test_data_dir_defaults_to_user_home():
    assert storage.data_dir({}) == (Path.home() / ".aktools" / "data").resolve()


def test_data_dir_follows_env(tmp_path):
    assert storage.data_dir(_env(tmp_path)) == (tmp_path / "data").resolve()


def test_file_name_depends_on_interface_and_params_only():
    a = storage.file_name(
        "stock_zh_a_hist_sina", {"symbol": "sh600519", "adjust": "qfq"}
    )
    b = storage.file_name(
        "stock_zh_a_hist_sina", {"adjust": "qfq", "symbol": "sh600519"}
    )
    c = storage.file_name(
        "stock_zh_a_hist_sina", {"symbol": "sh600000", "adjust": "qfq"}
    )
    assert a == b != c
    assert a.startswith("stock_zh_a_hist_sina-") and a.endswith(".csv")


def test_save_csv_writes_utf8_without_bom_inside_data_dir(tmp_path):
    path, written = storage.save_csv(
        "aktools_fake", {"symbol": "1"}, DF, _env(tmp_path)
    )
    assert written is True
    assert path.parent == (tmp_path / "data").resolve()
    raw = path.read_bytes()
    # 给程序读的文件不带 BOM，否则第一列的列名会变成 "\ufeffdate"
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert raw.decode("utf-8").splitlines()[0] == "date,open,名称"
    back = pd.read_csv(path)
    assert list(back.columns) == ["date", "open", "名称"]
    assert back["open"].tolist() == [1771.63, 1576.85]
    assert not list(path.parent.glob("*.tmp"))


def test_save_csv_does_not_rewrite_identical_content(tmp_path):
    """内容没变就不重写：AKQuant 按文件的修改时间识别数据集，重写一次就多缓存一份"""
    env = _env(tmp_path)
    path, _ = storage.save_csv("aktools_fake", {}, DF, env)
    os.utime(path, (1_700_000_000, 1_700_000_000))
    old = time.time() - 3600
    os.utime(path, (old, old))
    before = path.stat().st_mtime_ns
    same, written = storage.save_csv("aktools_fake", {}, DF, env)
    assert same == path and written is False
    assert path.stat().st_mtime_ns == before
    _, written = storage.save_csv("aktools_fake", {}, DF.assign(open=[1.0, 2.0]), env)
    assert written is True
    assert path.stat().st_mtime_ns != before


def test_save_csv_preserves_unrelated_files(tmp_path):
    env = _env(tmp_path)
    directory = storage.data_dir(env)
    directory.mkdir()
    name = storage.file_name("aktools_fake", {})
    files = [
        directory / "notes.csv",
        directory / storage.file_name("other", {}),
        directory / (name + ".aktools"),
        directory / (name + ".tmp"),
    ]
    for path in files:
        path.write_bytes(b"private")
        os.utime(path, (1, 1))

    storage.save_csv("aktools_fake", {}, DF, env)
    for path in files:
        assert path.read_bytes() == b"private"


def test_save_csv_preserves_pending_update(tmp_path, monkeypatch):
    # 旧文件即将被替换时，另一请求不能将其清理，读者应始终能看到完整文件。
    env = _env(tmp_path)
    target, _ = storage.save_csv("old", {}, DF, env)
    os.utime(target, (1, 1))
    before = target.read_bytes()
    replace = os.replace

    def interleave(src, dst):
        if dst == target:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(storage.save_csv, "other", {}, DF, env).result(timeout=10)
            assert target.read_bytes() == before
        replace(src, dst)

    monkeypatch.setattr(os, "replace", interleave)
    storage.save_csv("old", {}, DF.assign(open=[1.0, 2.0]), env)
    assert pd.read_csv(target)["open"].tolist() == [1.0, 2.0]


def test_save_csv_concurrent_writers_use_separate_files(tmp_path, monkeypatch):
    env = _env(tmp_path)
    replace = os.replace
    pending = []

    def interleave(src, dst):
        pending.append(src)
        if len(pending) == 1:
            storage.save_csv("same", {}, DF.assign(open=[1.0, 2.0]), env)
        replace(src, dst)

    monkeypatch.setattr(os, "replace", interleave)
    path, _ = storage.save_csv("same", {}, DF, env)
    assert len(set(pending)) == 2
    assert pd.read_csv(path)["open"].tolist() == DF["open"].tolist()
    assert not list(path.parent.glob("*.tmp"))
