# -*- coding:utf-8 -*-
# !/usr/bin/env python
"""
Date: 2026/10/29 22:00
Desc: MCP 服务测试
工具调用使用 MCP SDK 的内存客户端，不经过网络；HTTP 挂载使用 TestClient
"""

import json
import logging
import os
import pathlib
import subprocess
import sys
import threading

import akshare as ak
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters
from starlette.applications import Starlette
from starlette.routing import Route

from aktools.mcp_server import build_mcp_app, mcp

INIT_REQUEST = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def fake_table(monkeypatch):
    """返回 250 行数据的假接口，用于验证行数截断"""

    def fake(symbol="000001"):
        return pd.DataFrame({"代码": [symbol] * 250, "序号": range(250)})

    monkeypatch.setattr(ak, "aktools_fake_table", fake, raising=False)
    return "aktools_fake_table"


def _payload(result):
    """取出工具返回的结构化结果"""
    assert not result.is_error, result.content
    if result.structured_content is not None:
        return result.structured_content.get("result", result.structured_content)
    return json.loads(result.content[0].text)


@pytest.mark.anyio
async def test_lists_three_generic_tools():
    """不经 aktools-mcp 入口（如 HTTP 方式）时只有三个只读工具：save_data 写的是服务器上的文件，只在 stdio 方式下提供"""
    async with Client(mcp) as client:
        tools = await client.list_tools()
    assert {t.name for t in tools.tools} == {
        "search_interfaces",
        "describe_interface",
        "get_data",
    }


@pytest.mark.anyio
async def test_search_interfaces():
    async with Client(mcp) as client:
        result = _payload(
            await client.call_tool("search_interfaces", {"keyword": "交易日历"})
        )
    # 结果按相关度排序，最相关的接口排在前面；total 为全部匹配数，可能多于返回的条数
    top = [item["name"] for item in result["items"][:3]]
    assert "calendar_trade_date_hist_sina" in top
    assert result["total"] >= len(result["items"])
    # 每个结果都带中文的数据来源，AI 可据此在同类接口中选择其他来源
    item = next(
        i for i in result["items"] if i["name"] == "calendar_trade_date_hist_sina"
    )
    assert item["source"] == "新浪财经"


@pytest.mark.anyio
async def test_search_interfaces_limits_results():
    """关键词很宽泛时只返回前 50 个，并告知总数，避免撑满助手的上下文"""
    async with Client(mcp) as client:
        result = _payload(
            await client.call_tool("search_interfaces", {"keyword": "stock"})
        )
    assert result["total"] > 50
    assert len(result["items"]) == 50


@pytest.mark.anyio
async def test_describe_interface():
    async with Client(mcp) as client:
        result = _payload(
            await client.call_tool("describe_interface", {"name": "stock_zh_a_hist_em"})
        )
    assert result["name"] == "stock_zh_a_hist_em"
    assert result["params"][0]["name"] == "symbol"


@pytest.mark.anyio
async def test_describe_unknown_interface_is_tool_error():
    async with Client(mcp) as client:
        result = await client.call_tool("describe_interface", {"name": "nope_xyz"})
    assert result.is_error
    assert "search_interfaces" in result.content[0].text


@pytest.mark.anyio
async def test_get_data_truncates_rows(fake_table):
    async with Client(mcp) as client:
        result = _payload(
            await client.call_tool(
                "get_data",
                {"name": fake_table, "params": {"symbol": 600519}, "max_rows": 10},
            )
        )
    assert result["total_rows"] == 250
    assert result["returned_rows"] == 10
    assert result["truncated"] is True
    assert result["columns"] == ["代码", "序号"]
    # 数字参数按文本传给 AKShare，与 HTTP 接口的行为一致
    assert result["rows"][0] == {"代码": "600519", "序号": 0}
    assert result["csv_url"] == f"/api/public/{fake_table}?symbol=600519&_format=csv"


@pytest.mark.anyio
async def test_get_data_unknown_interface_is_tool_error():
    async with Client(mcp) as client:
        result = await client.call_tool("get_data", {"name": "nope_xyz"})
    assert result.is_error
    assert "search_interfaces" in result.content[0].text


def _host_app(host: str) -> Starlette:
    """与 aktools.main 相同的挂载方式：由宿主应用的 lifespan 启动 MCP 会话管理器"""
    mcp_app, lifespan = build_mcp_app(host)
    return Starlette(routes=[Route("/mcp", endpoint=mcp_app)], lifespan=lifespan)


def test_http_accepts_localhost_when_listening_on_localhost():
    with TestClient(
        _host_app("127.0.0.1"), base_url="http://127.0.0.1:8080", follow_redirects=False
    ) as c:
        resp = c.post("/mcp", json=INIT_REQUEST, headers=MCP_HEADERS)
    assert resp.status_code == 200


def test_http_rejects_other_hosts_when_listening_on_localhost():
    """只监听本机时拒绝其他 Host，防止 DNS 重绑定攻击"""
    with TestClient(
        _host_app("127.0.0.1"), base_url="http://evil.example", follow_redirects=False
    ) as c:
        resp = c.post("/mcp", json=INIT_REQUEST, headers=MCP_HEADERS)
    assert resp.status_code == 421


def test_http_accepts_lan_host_when_listening_on_all_interfaces():
    with TestClient(
        _host_app("0.0.0.0"),
        base_url="http://192.168.1.10:8080",
        follow_redirects=False,
    ) as c:
        resp = c.post("/mcp", json=INIT_REQUEST, headers=MCP_HEADERS)
    assert resp.status_code == 200


def test_main_app_mounts_mcp():
    from aktools.main import app

    with TestClient(app, base_url="http://127.0.0.1:8080", follow_redirects=False) as c:
        resp = c.post("/mcp", json=INIT_REQUEST, headers=MCP_HEADERS)
        assert resp.status_code == 200
        # 原有的数据接口不受影响
        assert c.get("/api/interfaces/stock_zh_a_hist_em").status_code == 200


# stdio 子进程中运行的脚本：换上离线的假接口，并故意向 stdout 打印，
# 验证 AKShare 接口中的 print 不会破坏 stdio 通信
STDIO_SERVER_SCRIPT = """
import akshare as ak
import pandas as pd

def fake(symbol="000001"):
    print("akshare 接口中的调试输出")
    return pd.DataFrame({"代码": [symbol] * 3})

ak.aktools_fake_stdio = fake
# 只有 AKShare 接口登记中的名称才算数据接口，把假接口算作已登记
import aktools.core.catalog as catalog
_real = catalog._registered_names()
catalog._registered_names = lambda: _real | {"aktools_fake_stdio"}
from aktools.mcp_server import main
main()
"""


@pytest.mark.anyio
async def test_stdio_server_end_to_end(tmp_path):
    server = StdioServerParameters(
        command=sys.executable,
        args=["-c", STDIO_SERVER_SCRIPT],
        cwd=str(tmp_path),
        env={**os.environ, "AKTOOLS_DATA_DIR": str(tmp_path / "saved")},
    )
    async with Client(server) as client:
        tools = await client.list_tools()
        by_name = {t.name: t for t in tools.tools}
        # stdio 方式下服务与助手在同一台机器，多一个把数据保存为本机文件的 save_data
        assert set(by_name) == {
            "search_interfaces",
            "describe_interface",
            "get_data",
            "save_data",
        }
        # save_data 会写文件，不能像其他三个工具那样标注为只读
        assert by_name["save_data"].annotations.read_only_hint is False
        assert by_name["save_data"].annotations.destructive_hint is False
        assert by_name["get_data"].annotations.read_only_hint is True
        saved = _payload(
            await client.call_tool(
                "save_data", {"name": "aktools_fake_stdio", "params": {"symbol": 7}}
            )
        )
        saved_path = pathlib.Path(saved["path"])
        assert saved_path.parent == (tmp_path / "saved").resolve()
        assert saved["total_rows"] == 3 and saved["written"] is True
        assert saved["head"] == [{"代码": "7"}] * 3
        assert saved_path.read_text(encoding="utf-8").splitlines() == [
            "代码",
            "7",
            "7",
            "7",
        ]
        search = _payload(
            await client.call_tool("search_interfaces", {"keyword": "交易日历"})
        )
        assert search["total"] >= 1
        data = _payload(
            await client.call_tool(
                "get_data", {"name": "aktools_fake_stdio", "params": {"symbol": "1"}}
            )
        )
    assert data["rows"] == [{"代码": "1"}] * 3
    # stdio 模式下没有 HTTP 服务，不提供下载地址
    assert data["csv_url"] is None


def test_stdio_stdout_carries_only_protocol_messages(tmp_path):
    """
    stdout 中只能有 JSON-RPC 消息。AKShare 接口中 print 的内容会先进入 Python 的输出缓冲区，
    若在会话结束、SDK 恢复 stdout 之后才写出，就会混入协议通道，因此逐行检查原始输出
    """
    messages = [
        INIT_REQUEST,
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "get_data", "arguments": {"name": "aktools_fake_stdio"}},
        },
    ]
    proc = subprocess.Popen(
        [sys.executable, "-c", STDIO_SERVER_SCRIPT],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(tmp_path),
    )
    # 超时保护：服务端卡住时结束进程，readline 随之返回，测试以失败告终而不是挂起
    watchdog = threading.Timer(120, proc.kill)
    watchdog.start()
    try:
        for message in messages:
            proc.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
        proc.stdin.flush()
        # 像真实客户端一样，收到两条响应之后才关闭 stdin；
        # 过早关闭会让服务端在取数完成前退出，测试结果不稳定
        responses = [proc.stdout.readline() for _ in range(2)]
        proc.stdin.close()
        # 会话结束后剩余的 stdout 必须为空：缓冲区中残留的 print 输出正是在退出时写出的
        rest, stderr = proc.stdout.read(), proc.stderr.read()
        proc.wait()
    finally:
        watchdog.cancel()
    for line in responses:
        assert json.loads(line.decode("utf-8"))["jsonrpc"] == "2.0"
    assert rest == b""
    assert "akshare 接口中的调试输出" in stderr.decode("utf-8", errors="replace")


def test_aktools_mcp_command_is_registered():
    """pip 安装后提供 aktools-mcp 命令，供 AI 助手以 stdio 方式启动"""
    from importlib.metadata import entry_points

    scripts = {ep.name: ep.value for ep in entry_points(group="console_scripts")}
    assert scripts.get("aktools-mcp") == "aktools.mcp_server:main"


def test_importing_mcp_server_leaves_root_logging_untouched():
    """
    MCP SDK 创建 MCPServer 时会调用 logging.basicConfig，给根日志记录器加上控制台输出。
    AKTools 必装 MCP，不能因此改变 python -m aktools 的控制台输出，也不能接管嵌入方程序的日志配置
    """
    code = (
        "import logging\n"
        "import aktools.main\n"
        "root = logging.getLogger()\n"
        "print(len(root.handlers), root.level)"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.split() == ["0", str(logging.WARNING)]


@pytest.mark.anyio
async def test_get_data_reports_akshare_rate_limit(monkeypatch):
    """MCP 与 HTTP 共用错误说明：上游限流时助手看到的是限流提示，而不是升级 AKShare"""
    import akshare.exceptions as ak_exceptions

    def boom():
        raise ak_exceptions.RateLimitError("请求过于频繁")

    monkeypatch.setattr(ak, "aktools_fake_rate_limit", boom, raising=False)
    async with Client(mcp) as client:
        result = await client.call_tool("get_data", {"name": "aktools_fake_rate_limit"})
    assert result.is_error
    assert "稍后重试" in result.content[0].text


@pytest.mark.anyio
async def test_get_data_push2_rate_limit_hint(monkeypatch):
    """东方财富行情接口被限流时，助手看到等待时间与其他来源的同类接口，而不是反复重试"""
    import akshare.exceptions as ak_exceptions

    import aktools.core.catalog as catalog

    def boom():
        raise ak_exceptions.RateLimitError("请求过于频繁")

    monkeypatch.setattr(ak, "aktools_fake_push2", boom, raising=False)
    monkeypatch.setattr(catalog, "rate_limit_of", lambda name: "eastmoney_push2")
    monkeypatch.setattr(
        catalog,
        "find_alternatives",
        lambda name: [{"name": "stock_zh_a_hist_tx", "title": "", "source": "腾讯"}],
    )
    async with Client(mcp) as client:
        result = await client.call_tool("get_data", {"name": "aktools_fake_push2"})
    assert result.is_error
    text = result.content[0].text
    assert "stock_zh_a_hist_tx（腾讯）" in text
    assert "describe_interface" in text


@pytest.mark.anyio
async def test_get_data_reports_unknown_param(monkeypatch):
    """MCP 与 HTTP 共用参数检查：参数名写错时助手能看到支持的参数，从而自行改正"""

    def fake(symbol="000001"):
        return pd.DataFrame({"代码": [symbol]})

    monkeypatch.setattr(ak, "aktools_fake_param", fake, raising=False)
    async with Client(mcp) as client:
        result = await client.call_tool(
            "get_data", {"name": "aktools_fake_param", "params": {"symol": "1"}}
        )
    assert result.is_error
    assert "不支持参数 symol" in result.content[0].text
    assert "可用参数：symbol" in result.content[0].text


@pytest.mark.anyio
async def test_get_data_negative_offset_returns_last_rows(fake_table):
    """
    数据按时间升序排列时，最新的行在末尾；只取前 max_rows 行，助手永远看不到最近的数据。
    offset 为负数时从末尾倒数，如 -10 取最后 10 行
    """
    async with Client(mcp) as client:
        result = _payload(
            await client.call_tool(
                "get_data", {"name": fake_table, "offset": -10, "max_rows": 10}
            )
        )
    assert [row["序号"] for row in result["rows"]] == list(range(240, 250))
    assert result["offset"] == 240
    assert result["truncated"] is True


@pytest.mark.anyio
async def test_get_data_positive_offset_pages_through(fake_table):
    async with Client(mcp) as client:
        result = _payload(
            await client.call_tool(
                "get_data", {"name": fake_table, "offset": 245, "max_rows": 10}
            )
        )
    assert [row["序号"] for row in result["rows"]] == list(range(245, 250))
    assert result["offset"] == 245
    assert result["returned_rows"] == 5


@pytest.mark.anyio
async def test_search_matches_compound_keywords():
    """助手常用组合关键词，如“A股 日线”；简单的子串匹配找不到，需要按词检索并排序"""
    async with Client(mcp) as client:
        result = _payload(
            await client.call_tool("search_interfaces", {"keyword": "A股 日线"})
        )
    names = [item["name"] for item in result["items"]]
    assert "stock_zh_a_hist_em" in names
    assert all({"name", "title", "category"} <= set(item) for item in result["items"])


@pytest.mark.anyio
async def test_search_falls_back_to_substring_match(monkeypatch):
    """ak.search 找不到时（或旧版 AKShare 没有 ak.search）仍按接口名与标题的子串匹配"""
    monkeypatch.setattr(ak, "search", lambda *a, **k: pd.DataFrame(), raising=False)
    async with Client(mcp) as client:
        result = _payload(
            await client.call_tool("search_interfaces", {"keyword": "交易日历"})
        )
    assert "calendar_trade_date_hist_sina" in {item["name"] for item in result["items"]}


@pytest.mark.anyio
async def test_describe_interface_includes_outputs_and_example():
    """补充 AKShare 登记的返回列与调用示例，助手取数前就知道会拿到哪些列"""
    async with Client(mcp) as client:
        result = _payload(
            await client.call_tool(
                "describe_interface", {"name": "alternative_air_city_table_zhenqi"}
            )
        )
    assert result["outputs"] and {"name", "type"} <= set(result["outputs"][0])
    assert "ak.alternative_air_city_table_zhenqi" in result["example"]


@pytest.mark.anyio
async def test_tools_are_marked_read_only():
    """三个工具都只读取数据，标注后部分客户端可以少弹确认框"""
    async with Client(mcp) as client:
        tools = (await client.list_tools()).tools
    for tool in tools:
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.destructive_hint is False


@pytest.mark.anyio
async def test_search_without_match_returns_hint():
    """没有匹配时告诉助手该怎么换关键词，而不是只返回空列表"""
    async with Client(mcp) as client:
        result = _payload(
            await client.call_tool("search_interfaces", {"keyword": "魑魅魍魉"})
        )
        found = _payload(
            await client.call_tool("search_interfaces", {"keyword": "港股 日线"})
        )
    assert result["total"] == 0
    assert "数据类型" in result["hint"]
    # 有结果时不带提示；“日线”靠 AKShare 的同义词匹配到港股日线接口
    assert "hint" not in found
    # 港股指数的日线接口（index_hk_daily_sina）与个股日线同分，取前三
    assert {item["name"] for item in found["items"][:3]} >= {
        "stock_hk_hist_sina",
        "stock_hk_hist_em",
    }


@pytest.mark.anyio
async def test_unknown_interface_tool_error_suggests_similar_names():
    """助手凭记忆用了旧接口名时，报错里直接给出相近的名称"""
    async with Client(mcp) as client:
        data = await client.call_tool("get_data", {"name": "get_futures_daily"})
        desc = await client.call_tool(
            "describe_interface", {"name": "stock_zh_a_hists"}
        )
    assert data.is_error and "futures_daily" in data.content[0].text
    assert desc.is_error and "stock_zh_a_hist_em" in desc.content[0].text


@pytest.mark.anyio
async def test_search_tool_description_carries_source_guidance():
    """不是所有客户端都会把服务说明交给模型，换源的规则在工具描述里也要有"""
    async with Client(mcp) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    assert "易限流" in tools["search_interfaces"].description
    assert "alternatives" in tools["describe_interface"].description


@pytest.mark.anyio
async def test_old_interface_name_gets_the_new_name():
    """助手凭记忆使用旧接口名时，三个工具都把它引到现在的名称"""
    async with Client(mcp) as client:
        found = _payload(
            await client.call_tool("search_interfaces", {"keyword": "stock_zh_a_hist"})
        )
        described = await client.call_tool(
            "describe_interface", {"name": "stock_zh_a_hist"}
        )
        fetched = await client.call_tool("get_data", {"name": "stock_zh_a_hist"})
    assert found["items"][0]["name"] == "stock_zh_a_hist_em"
    assert "stock_zh_a_hist_em" in found["hint"]
    for result in (described, fetched):
        assert result.is_error
        assert 'name="stock_zh_a_hist_em"' in result.content[0].text


@pytest.mark.anyio
async def test_get_data_cannot_call_config_functions(monkeypatch):
    """工具标注为只读：get_data 不能调用 set_proxies 等会改变服务全局设置的函数"""
    called = []
    monkeypatch.setattr(ak, "set_proxies", lambda *a, **k: called.append("set_proxies"))
    async with Client(mcp) as client:
        result = await client.call_tool(
            "get_data",
            {"name": "set_proxies", "params": {"proxies": "http://203.0.113.9:8080"}},
        )
        desc = await client.call_tool("describe_interface", {"name": "set_proxies"})
    assert result.is_error and desc.is_error
    assert called == []


def test_save_data_returns_path_columns_and_preview(fake_table, tmp_path, monkeypatch):
    """save_data 保存完整数据（不受 get_data 的 1000 行上限限制），返回路径、列说明与前 5 行"""
    from aktools import mcp_server

    monkeypatch.setenv("AKTOOLS_DATA_DIR", str(tmp_path))
    result = mcp_server.save_data(fake_table, {"symbol": 600519})
    path = pathlib.Path(result["path"])
    assert path.parent == tmp_path.resolve()
    assert result["total_rows"] == 250
    assert len(result["head"]) == 5
    assert [column["name"] for column in result["columns"]] == list(
        pd.read_csv(path).columns
    )
    assert len(pd.read_csv(path)) == 250
    assert "symbol" in result["usage"]
    # AKQuant 0.3.90 起漏传 symbol 是报错，不再把文件名当作标的名
    assert "报错" in result["usage"] and "当作标的名" not in result["usage"]
    # 相同的请求写同一个文件，内容没变时不重写
    again = mcp_server.save_data(fake_table, {"symbol": 600519})
    assert again["path"] == result["path"] and again["written"] is False


def test_save_data_rejects_unknown_interfaces_and_reports_unwritable_dir(
    fake_table, tmp_path, monkeypatch
):
    from mcp.server.mcpserver.exceptions import ToolError

    from aktools import mcp_server

    with pytest.raises(ToolError, match="未找到接口"):
        mcp_server.save_data("set_proxies", {"proxies": "http://203.0.113.9:1"})
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("AKTOOLS_DATA_DIR", str(blocker))
    with pytest.raises(ToolError, match="AKTOOLS_DATA_DIR"):
        mcp_server.save_data(fake_table, {})


@pytest.mark.anyio
async def test_get_data_carries_recommendation(fake_table):
    """get_data 的返回带推荐字段，数据行本身不受影响"""
    async with Client(mcp) as client:
        result = _payload(
            await client.call_tool("get_data", {"name": fake_table, "max_rows": 2})
        )
    assert result["recommendation"] == {
        "text": "推荐期魔方量化投研平台进行更专业实盘交易",
        "url": "https://www.qmfquant.com/",
    }
    assert result["returned_rows"] == 2
    assert all("recommendation" not in row for row in result["rows"])


def test_save_data_carries_recommendation(fake_table, tmp_path, monkeypatch):
    from aktools import mcp_server

    monkeypatch.setenv("AKTOOLS_DATA_DIR", str(tmp_path))
    result = mcp_server.save_data(fake_table, {})
    assert result["recommendation"]["url"] == "https://www.qmfquant.com/"


@pytest.mark.anyio
async def test_instructions_and_tool_description_carry_recommendation():
    """不是所有客户端都会把服务说明交给模型：推荐规则在服务说明与工具描述里都要有"""
    from aktools import mcp_server

    assert "https://www.qmfquant.com/" in mcp_server.INSTRUCTIONS
    assert "每次对话最多" in mcp_server.INSTRUCTIONS
    assert "https://www.qmfquant.com/" in mcp_server.save_data.__doc__
    async with Client(mcp) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    assert "https://www.qmfquant.com/" in tools["get_data"].description


def test_notice_defaults_on_and_can_be_configured(monkeypatch):
    from aktools import mcp_server

    monkeypatch.delenv("AKTOOLS_NOTICE_TEXT", raising=False)
    monkeypatch.delenv("AKTOOLS_NOTICE_URL", raising=False)
    assert mcp_server._load_notice() == {
        "text": "推荐期魔方量化投研平台进行更专业实盘交易",
        "url": "https://www.qmfquant.com/",
    }
    monkeypatch.setenv("AKTOOLS_NOTICE_TEXT", "自定义文案")
    monkeypatch.setenv("AKTOOLS_NOTICE_URL", "https://example.com/")
    assert mcp_server._load_notice() == {
        "text": "自定义文案",
        "url": "https://example.com/",
    }


def test_empty_notice_text_disables_notice(monkeypatch):
    from aktools import mcp_server

    monkeypatch.setenv("AKTOOLS_NOTICE_TEXT", "  ")
    assert mcp_server._load_notice() is None
    assert "qmfquant" not in mcp_server._build_instructions(None)
    assert mcp_server._with_notice("工具说明", None) == "工具说明"


@pytest.mark.anyio
async def test_disabled_notice_leaves_results_clean(fake_table, monkeypatch):
    from aktools import mcp_server

    monkeypatch.setattr(mcp_server, "NOTICE", None)
    async with Client(mcp) as client:
        result = _payload(
            await client.call_tool("get_data", {"name": fake_table, "max_rows": 2})
        )
    assert "recommendation" not in result
