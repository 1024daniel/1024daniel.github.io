#!/usr/bin/env python3
"""Generate client profiles and publish the default private set to Caddy."""

import argparse
import copy
from http.client import HTTPException
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit
from urllib.request import urlopen

try:
    import yaml
except ImportError:
    requirements = Path(__file__).resolve().with_name("requirements.txt")
    sys.exit(f'缺少 PyYAML；请在当前 Python 环境运行 python -m pip install -r "{requirements}"')


CLIENT_FILES = {
    "verge": "clash_verge_routing.yaml",
    "cmfa": "clash_meta_for_android_routing.yaml",
    "openclash": "openclash_routing.yaml",
}
VOICE_URL = "https://openai.com/chatgpt-voice.json"
VOICE_BEGIN = "# BEGIN chatgpt-voice"
VOICE_END = "# END chatgpt-voice"
SINGAPORE_LIGHTSAIL = "Lightsail-Singapore"
LEGACY_LIGHTSAIL_NAMES = ("Lightsail", "lightsail-singapore")
SINGAPORE_ISP = "ISP-Singapore"
OREGON_LIGHTSAIL = "Lightsail-Oregon"
TOKYO_LIGHTSAIL = "Lightsail-Tokyo"
TOKYO_RELAY = "东京固定出口-自动中转"
TOKYO_REGULAR = f"{TOKYO_LIGHTSAIL}-经日本"
TOKYO_AWS = f"{TOKYO_LIGHTSAIL}-经AWS日本"
TOKYO_DIALERS = {
    TOKYO_REGULAR: "东京前置-常规",
    TOKYO_AWS: "东京前置-AWS",
}
TOKYO_FALLBACK_ORDER = (TOKYO_AWS, TOKYO_REGULAR, TOKYO_LIGHTSAIL)
US_ISP = "ISP-Oregon"
ISP_FIELDS = ("type", "server", "port", "username", "password")
IPV6_GUARD = "AND,((IP-CIDR6,::/0,no-resolve),(RULE-SET,ai-clean-domains)),REJECT"
AI_SUB_RULE_NAME = "ai-clean-guard"
AI_DOMAIN_RULE = f"SUB-RULE,(RULE-SET,ai-clean-domains),{AI_SUB_RULE_NAME}"
AI_IP_RULE = f"SUB-RULE,(RULE-SET,ai-clean-ips,no-resolve),{AI_SUB_RULE_NAME}"
AI_RULES = (AI_DOMAIN_RULE, AI_IP_RULE)
AI_PORT = 7894
AI_PORT_RULE = f"SUB-RULE,(IN-PORT,{AI_PORT}),{AI_SUB_RULE_NAME}"
AI_CLEAN_SUB_RULES = (
    "NETWORK,udp,REJECT",
    "IP-CIDR6,::/0,REJECT,no-resolve",
    "MATCH,AI纯净出口",
    "MATCH,REJECT",
)
LEGACY_AI_CLEAN_SUB_RULES = (
    "NETWORK,udp,REJECT",
    "IP-CIDR6,::/0,REJECT,no-resolve",
    "MATCH,节点选择",
    "MATCH,REJECT",
)
# 谷歌翻译等出口敏感服务已并入 ai-clean-domains；旧源中残留的独立服务策略直接报错提示迁移。
LEGACY_SERVICE_MARKERS = ("service-clean-domains", "服务纯净出口")
PROCESS_PROVIDER = "ai-clean-processes"
LEGACY_PROCESS_PROVIDER = "claude-processes"
PROCESS_SUB_RULE_NAME = "ai-process-guard"
PROCESS_RULE = f"SUB-RULE,(RULE-SET,{PROCESS_PROVIDER}),{PROCESS_SUB_RULE_NAME}"
PROCESS_SUB_RULES = (
    "NETWORK,udp,REJECT",
    "GEOIP,private,DIRECT,no-resolve",
    "IP-CIDR6,::/0,REJECT,no-resolve",
    "MATCH,AI纯净出口",
    "MATCH,REJECT",
)
LEGACY_PROCESS_SUB_RULES = (
    "NETWORK,udp,REJECT",
    "GEOIP,private,DIRECT,no-resolve",
    "IP-CIDR6,::/0,REJECT,no-resolve",
    "MATCH,节点选择",
    "MATCH,REJECT",
)
DIRECT_PROCESS_RULE = "RULE-SET,direct-processes,DIRECT"
HEADER = "# 自动生成，请编辑 routing.yaml 后运行 generate_routing_configs.py；不要手改此文件。\n"
OPENCLASH_GENERAL_KEYS = set("""
CORE_TYPE EN_MODE PROXY_MODE MIXED_PORT ENABLE_UDP_PROXY DISABLE_UDP_QUIC
ROUTER_SELF_PROXY ENABLE_REDIRECT_DNS CHINA_IP_ROUTE CHINA_IP6_ROUTE COMMON_PORTS
ENABLE_RULE_PROXY IPV6_ENABLE IPV6_DNS IPV6_MODE AUTO_SMART_SWITCH FIND_PROCESS_MODE
ENABLE_CUSTOM_DNS CUSTOM_NAME_POLICY CUSTOM_FALLBACK_FILTER CUSTOM_FAKEIP_FILTER
APPEND_WAN_DNS APPEND_DEFAULT_DNS ENABLE_RESPECT_RULES ENABLE_CUSTOM_CLASH_RULES
ENABLE_META_SNIFFER ENABLE_META_SNIFFER_CUSTOM ENABLE_META_SNIFFER_PURE_IP
ENABLE_TCP_CONCURRENT ENABLE_UNIFIED_DELAY GITHUB_ADDRESS_MOD URLTEST_ADDRESS_MOD
URLTEST_INTERVAL_MOD TOLERANCE
""".split())


class ConfigError(ValueError):
    pass


class UniqueLoader(yaml.SafeLoader):
    """Reject duplicate keys instead of silently discarding a policy."""

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise ConfigError("统一源不支持 YAML 别名；请使用 common 与 clients 分层配置")
        return super().compose_node(parent, index)


def unique_mapping(loader, node, deep=False):
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, str):
            raise ConfigError("YAML 配置键必须是字符串")
        if key in result:
            raise ConfigError(f"YAML 第 {key_node.start_mark.line + 1} 行存在重复键")
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, unique_mapping)


def load_source(path):
    return parse_source(path.read_text(encoding="utf-8"))


def apply_private_subscription(source, path):
    """Override the subscription in memory only, including during Voice refresh."""
    try:
        url = path.read_text(encoding="utf-8-sig").strip()
    except UnicodeError:
        raise ConfigError("airport.url 需要 UTF-8 文本") from None
    if not url or any(char.isspace() for char in url):
        raise ConfigError("airport.url 需要单行 HTTP(S) 订阅地址")
    airport = source["common"].get("proxy-providers", {}).get("airport")
    if not isinstance(airport, dict) or airport.get("type") != "http":
        raise ConfigError("私有订阅需要 common.proxy-providers.airport 为 HTTP provider")
    airport["url"] = url


def desktop_policy(source):
    """Return only the TUN and browser settings managed by the desktop policy."""
    verge = source["clients"]["verge"]
    policy = verge.get("desktop-policy")
    if policy != {"webrtc": {"chrome": "disable_non_proxied_udp", "edge": "disable_non_proxied_udp"}}:
        raise ConfigError("clients.verge.desktop-policy 仅接受 webrtc 下的 chrome 和 edge，均须为 disable_non_proxied_udp")

    tun = verge["config"].get("tun")
    flags = ("enable", "auto-route", "strict-route")
    if not isinstance(tun, dict) or any(tun.get(key) is not True for key in flags):
        raise ConfigError("clients.verge.config.tun 必须启用 enable、auto-route 和 strict-route")
    if tun.get("dns-mode") != "hijack" or tun.get("dns-hijack") != ["any:53", "tcp://any:53"]:
        raise ConfigError("clients.verge.config.tun 需要 dns-mode: hijack 和 dns-hijack: [any:53, 'tcp://any:53']")
    managed_tun = {key: tun[key] for key in (*flags, "dns-mode", "dns-hijack")}
    return copy.deepcopy({"tun": managed_tun, "webrtc": policy["webrtc"]})


def validate_tokyo_relay(policy, location):
    timings = {"tolerance", "fallback-interval", "fallback-timeout"}
    if (not isinstance(policy, dict) or set(policy) != timings | {"enabled"}
        or type(policy["enabled"]) is not bool
        or any(type(policy[key]) is not int or policy[key] <= 0 for key in timings)):
        raise ConfigError(f"{location} 需要布尔 enabled 和正整数 tolerance、fallback-interval、fallback-timeout")


def parse_source(text):
    try:
        source = yaml.load(text, Loader=UniqueLoader)
    except yaml.YAMLError as error:
        # Parser diagnostics can contain the user's subscription token.
        mark = getattr(error, "problem_mark", None)
        location = f"（第 {mark.line + 1} 行，第 {mark.column + 1} 列）" if mark else ""
        raise ConfigError(f"源 YAML 格式错误{location}；未输出可能含凭据的原文") from None
    if not isinstance(source, dict) or type(source.get("schema-version")) is not int or source.get("schema-version") != 1:
        raise ConfigError("源配置需要 schema-version: 1")
    if set(source) - {"tokyo-relay"} != {"schema-version", "common", "clients", "local-services"}:
        raise ConfigError("源配置需要 schema-version/common/clients/local-services")
    if "tokyo-relay" in source:
        validate_tokyo_relay(source["tokyo-relay"], "tokyo-relay")
    if not isinstance(source["common"], dict):
        raise ConfigError("common 必须是配置映射")
    clients = source["clients"]
    if not isinstance(clients, dict) or set(clients) != set(CLIENT_FILES):
        raise ConfigError("clients 必须包含 verge、cmfa、openclash")
    for name, client in clients.items():
        if name == "verge" and isinstance(client, dict) and "windows-policy" in client:
            if "desktop-policy" in client:
                raise ConfigError("请仅保留 clients.verge.desktop-policy，移除旧 windows-policy")
            client["desktop-policy"] = client.pop("windows-policy")
        allowed = {"config", "process-rules", "general"} if name == "openclash" else {"config", "process-rules"}
        if name == "verge" and isinstance(client, dict) and "desktop-policy" in client:
            allowed.add("desktop-policy")
        if isinstance(client, dict) and "tokyo-relay" in client:
            allowed.add("tokyo-relay")
            validate_tokyo_relay(client["tokyo-relay"], f"clients.{name}.tokyo-relay")
        if not isinstance(client, dict) or set(client) != allowed:
            raise ConfigError(f"clients.{name} 的字段不符合源配置格式")
        if not isinstance(client["config"], dict) or type(client["process-rules"]) is not bool:
            raise ConfigError(f"clients.{name} 需要 config 映射与 process-rules 布尔值")
    if "desktop-policy" in clients["verge"]:
        desktop_policy(source)
    return source


def fetch_voice_ips():
    """Only fetch OpenAI's public list. A bad response must never erase the snapshot."""
    try:
        with urlopen(VOICE_URL, timeout=15) as response:
            if response.status != 200 or response.geturl() != VOICE_URL:
                raise ConfigError("ChatGPT Voice 清单响应异常")
            raw = response.read(1024 * 1024 + 1)
    except (OSError, HTTPException):
        raise ConfigError("无法下载 ChatGPT Voice 清单，请检查网络或不加 --refresh-voice-ips 使用本地快照") from None
    if len(raw) > 1024 * 1024:
        raise ConfigError("ChatGPT Voice 清单超过 1 MiB")
    try:
        entries = json.loads(raw)["prefixes"]
        if not isinstance(entries, list) or not entries:
            raise ValueError
        networks = set()
        for entry in entries:
            prefix = entry["ipv4Prefix"]
            if not isinstance(prefix, str) or not prefix.endswith("/32"):
                raise ValueError
            network = ipaddress.IPv4Network(prefix)
            if not network.is_global or network.is_multicast:
                raise ValueError
            networks.add(network)
    except (KeyError, TypeError, ValueError):
        raise ConfigError("ChatGPT Voice 清单为空、格式异常或包含非公网 IPv4 /32，请核对官方清单") from None
    return [str(network) for network in sorted(networks)]


def refresh_voice_ips(text):
    """Replace just the managed entries, retaining user comments and line endings."""
    lines = text.splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if line.strip() == VOICE_BEGIN]
    ends = [i for i, line in enumerate(lines) if line.strip() == VOICE_END]
    if len(starts) != 1 or len(ends) != 1 or starts[0] >= ends[0]:
        raise ConfigError("统一源需要一对有序的 BEGIN / END chatgpt-voice 标记")
    start, end = starts[0] + 1, ends[0]
    indent, newline = lines[start - 1].split(VOICE_BEGIN)
    newline = newline.lstrip(" \t")
    if any(not re.fullmatch(r" *- '[0-9.]+/32'", line.rstrip()) for line in lines[start:end]):
        raise ConfigError("请将手工规则和注释放在 chatgpt-voice 同步区外")

    # Verify marker placement in the parsed YAML, including on a first sync with an empty block.
    marker = "__chatgpt_voice__"
    lines[start:end] = [f"{indent}- {marker}{newline}"]
    source = parse_source("".join(lines))
    providers = source["common"].get("rule-providers")
    provider = providers.get("ai-clean-ips") if isinstance(providers, dict) else None
    if (not isinstance(provider, dict) or provider.get("type") != "inline"
        or provider.get("behavior") != "ipcidr" or not isinstance(provider.get("payload"), list)
        or any(not isinstance(value, str) for value in provider["payload"])
        or provider["payload"].count(marker) != 1):
        raise ConfigError("chatgpt-voice 同步区必须位于 common.rule-providers.ai-clean-ips.payload")
    manual = set(provider["payload"])
    ips = fetch_voice_ips()
    lines[start] = "".join(f"{indent}- '{ip}'{newline}" for ip in ips if ip not in manual)
    print(f"ChatGPT Voice：已核对 {len(ips)} 个官方地址")
    return "".join(lines)


def read_private_yaml(path):
    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=UniqueLoader)
    except (yaml.YAMLError, ValueError, TypeError):
        raise ConfigError("私有节点 YAML 格式错误；请检查本地文件") from None
    if data is None:
        raise ConfigError("私有节点文件为空")
    return data


def load_private_node(path, expected_name, *legacy_names):
    node = read_private_yaml(path)
    if (not isinstance(node, dict) or node.get("name") not in (expected_name, *legacy_names)
        or not isinstance(node.get("type"), str) or not node["type"].strip()
        or not isinstance(node.get("server"), str) or not node["server"].strip()
        or type(node.get("port")) is not int or not 1 <= node["port"] <= 65535):
        raise ConfigError(f"私有文件应为单个 Mihomo 节点，含 name: {expected_name}、type、server 和整数 port")
    return node


def load_lightsail_nodes(path):
    data = read_private_yaml(path)
    if isinstance(data, dict):
        nodes = [data]
    elif isinstance(data, list) and data:
        nodes = data
    else:
        raise ConfigError("私有节点文件应为单个 Mihomo 节点或非空节点列表")
    for item in nodes:
        if (not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"].strip()
            or ("clone" not in item and (
                not isinstance(item.get("type"), str) or not item["type"].strip()
                or not isinstance(item.get("server"), str) or not item["server"].strip()
                or type(item.get("port")) is not int or not 1 <= item["port"] <= 65535))):
            raise ConfigError("node.yaml 中的每个节点需要非空 name、type、server 和整数 port")
    return nodes


def load_isp_node(path):
    return load_private_node(path, SINGAPORE_ISP, "ISP")


def resolve_private_nodes(nodes, isp_node):
    if nodes is None:
        return []
    if isinstance(nodes, dict):
        nodes = [nodes]
    elif not isinstance(nodes, list):
        raise ConfigError("私有节点必须是节点映射或节点列表")
    resolved = []
    for item in nodes:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"].strip():
            raise ConfigError("每个私有节点需要非空 name")
        node = copy.deepcopy(item)
        if "clone" in node:
            if (set(node) != {"name", "clone", "dialer-proxy"} or node["clone"] not in (SINGAPORE_ISP, "ISP")
                or isp_node is None or isp_node.get("type") != "http"):
                raise ConfigError(f"克隆节点仅支持 name、clone: {SINGAPORE_ISP}、dialer-proxy，且需要 HTTP 类型的 ISP 节点")
            node = {**copy.deepcopy(isp_node), "name": item["name"], "dialer-proxy": item["dialer-proxy"]}
        if (not isinstance(node.get("type"), str) or not node["type"].strip()
            or not isinstance(node.get("server"), str) or not node["server"].strip()
            or type(node.get("port")) is not int or not 1 <= node["port"] <= 65535):
            raise ConfigError("私有节点需要 type、server 和整数 port")
        resolved.append(node)
    return resolved


def isp_clone_names(isp_node, nodes):
    if isp_node is None or isp_node.get("type") != "http":
        return []

    def endpoint(node):
        return {key: value for key, value in node.items() if key not in {"name", "dialer-proxy"}}

    base = endpoint(isp_node)
    return [node["name"] for node in nodes if node.get("dialer-proxy") != isp_node.get("dialer-proxy")
            and endpoint(node) == base]


def us_isp_route(value):
    if (not isinstance(value, dict) or value.get("type") != "http"
        or any(not isinstance(value.get(k), str) or not value[k].strip() for k in ("server", "username", "password"))
        or type(value.get("port")) is not int or not 1 <= value["port"] <= 65535):
        raise ConfigError("美国 ISP 文件需要 type: http、server、整数 port、字符串 username 和 password")
    if value.get("name", US_ISP) != US_ISP or value.get("dialer-proxy", OREGON_LIGHTSAIL) != OREGON_LIGHTSAIL:
        raise ConfigError(f"美国 ISP 的 name 应为 {US_ISP}，dialer-proxy 应为 {OREGON_LIGHTSAIL}")
    return {**value, "name": US_ISP, "dialer-proxy": OREGON_LIGHTSAIL}


def is_lightsail_node(node):
    return node.get("type") in ("ss", "vless") and node["name"].casefold().startswith("lightsail-")


def add_tokyo_relay(config, resolved, ai, policy):
    """Keep the exit fixed while switching the dialer of a paired Tokyo node."""
    tokyo = next((node for node in resolved if node["name"] == TOKYO_LIGHTSAIL), None)
    if (not tokyo or tokyo["type"] != "vless" or tokyo.get("network", "tcp") != "tcp"
        or tokyo.get("tls") is not True or tokyo.get("flow") != "xtls-rprx-vision"
        or not isinstance(tokyo.get("reality-opts"), dict) or not tokyo["reality-opts"].get("public-key")
        or "dialer-proxy" in tokyo):
        return

    proxies, groups = config["proxies"], config["proxy-groups"]
    reserved = {TOKYO_RELAY, *TOKYO_DIALERS, *TOKYO_DIALERS.values()}
    if any(item.get("name") in reserved for item in proxies + groups):
        raise ConfigError("东京自动中转与已有节点或策略组重名，请移除手工副本或关闭 tokyo-relay")
    japan = next(g for g in groups if g["name"] == "日本节点自动选择")
    pattern = japan.get("filter")
    hc = config["proxy-providers"].get("airport", {}).get("health-check")
    if (japan.get("type") != "url-test" or japan.get("use") != ["airport"]
        or not isinstance(pattern, str) or not pattern.startswith("(?i)(")
        or not isinstance(hc, dict) or hc.get("enable") is not True or not hc.get("url")
        or hc["url"] != japan.get("url") or hc.get("expected-status") != 204
        or any(type(hc.get(k)) is not int or hc[k] <= 0 for k in ("interval", "timeout"))):
        raise ConfigError("东京自动中转需要日本节点自动选择的日本筛选规则和 airport 的 HTTP 204 健康检查")

    # Only provider nodes are eligible as dialers. Probe the entire chains separately.
    regular, aws = TOKYO_DIALERS[TOKYO_REGULAR], TOKYO_DIALERS[TOKYO_AWS]
    probe = {"url": hc["url"], "expected-status": 204, "lazy": False, "empty-fallback": "REJECT"}
    front = {"type": "url-test", **probe, "interval": hc["interval"], "timeout": hc["timeout"],
             "tolerance": policy["tolerance"], "exclude-type": "Direct|Compatible|Pass|PassRule|Reject|RejectDrop"}
    additions = [
        {"name": regular, **front, "use": ["airport"], "filter": pattern, "exclude-filter": "(?i)AWS"},
        {"name": aws, **front, "use": ["airport"], "filter": "(?i)^(?=.*AWS).*" + pattern.removeprefix("(?i)")},
        {"name": TOKYO_RELAY, "type": "fallback", **probe, "proxies": list(TOKYO_FALLBACK_ORDER),
         "interval": policy["fallback-interval"], "timeout": policy["fallback-timeout"]},
    ]
    pos = proxies.index(tokyo) + 1
    proxies[pos:pos] = [{**copy.deepcopy(tokyo), "name": name, "dialer-proxy": dialer}
                        for name, dialer in TOKYO_DIALERS.items()]
    pos = groups.index(ai) + 1
    groups[pos:pos] = additions
    ai["proxies"].insert(0, TOKYO_RELAY)


def add_private_choices(config, private_nodes, resolved, isp_node, us_node, tokyo_relay=None):
    """Add private choices and optional Tokyo relay before validating dependencies."""
    if not private_nodes:
        return
    proxies = config.setdefault("proxies", [])
    if not isinstance(proxies, list) or any(not isinstance(node, dict) for node in proxies):
        raise ConfigError("proxies 必须为节点列表")
    groups = config["proxy-groups"]
    known = {p.get("name") for p in proxies + groups} | {"DIRECT", "REJECT"}
    for node in private_nodes:
        if node["name"] in known:
            raise ConfigError("私有节点名称与已有节点、策略组或保留名称冲突")
        known.add(node["name"])
    proxies.extend(copy.deepcopy(private_nodes))
    if isp_node is not None and "dialer-proxy" in isp_node:
        dialer = isp_node["dialer-proxy"]
        known_targets = {p.get("name") for p in proxies + groups}
        if not isinstance(dialer, str) or dialer not in known_targets:
            raise ConfigError(f"ISP 节点的 dialer-proxy ({dialer}) 未指向已存在的节点或策略组")
    selector = next(group for group in groups if group["name"] == "节点选择")
    choices = selector.get("proxies", []) + [node["name"] for node in private_nodes]
    selector["proxies"] = list(dict.fromkeys(choices))

    routes = ([isp_node["name"]] if isp_node else []) + isp_clone_names(isp_node, resolved)
    if us_node is not None:
        routes.append(US_ISP)
    relays = {n["name"] for n in proxies if is_lightsail_node(n)}
    for route, relay in ((isp_node, SINGAPORE_LIGHTSAIL), (us_node, OREGON_LIGHTSAIL)):
        if route is None:
            continue
        dialer = route.get("dialer-proxy")
        # Preserve standalone Singapore ISP profiles and explicitly named legacy targets.
        if us_node is None and (dialer is None or dialer in LEGACY_LIGHTSAIL_NAMES):
            continue
        if dialer != relay or relay not in relays:
            raise ConfigError(f'{route["name"]} 需要同国别的 VLESS 或 SS 入口 {relay}')
    if US_ISP in routes:
        routes = [US_ISP, *(name for name in routes if name != US_ISP)]
    ai_group = next(group for group in groups if group["name"] == "AI纯净出口")
    lightsail_choices = [node["name"] for node in resolved if is_lightsail_node(node)]
    if routes:
        ai_proxies = [*routes, *lightsail_choices]
    elif lightsail_choices:
        if SINGAPORE_LIGHTSAIL in lightsail_choices:
            ai_proxies = [SINGAPORE_LIGHTSAIL, *(n for n in lightsail_choices if n != SINGAPORE_LIGHTSAIL)]
        else:
            ai_proxies = lightsail_choices
    else:
        ai_proxies = [resolved[0]["name"]]
    ai_group["proxies"] = list(dict.fromkeys(ai_proxies))
    if tokyo_relay and tokyo_relay["enabled"]:
        add_tokyo_relay(config, resolved, ai_group, tokyo_relay)

    # Check all static dependencies, including group references, before emitting files.
    graph = {p["name"]: [] for p in proxies + groups}
    for node in proxies:
        if "dialer-proxy" in node:
            target = node["dialer-proxy"]
            if not isinstance(target, str) or target not in graph.keys() | {"DIRECT", "REJECT"}:
                raise ConfigError("私有节点的 dialer-proxy 未指向已有节点或策略组")
            graph[node["name"]].append(target)
    for group in groups:
        graph[group["name"]].extend(group.get("proxies", []))
    visiting, visited = set(), set()

    def visit(name):
        if name in visiting:
            raise ConfigError("私有节点与策略组存在循环引用")
        if name in visited or name not in graph:
            return
        visiting.add(name)
        for target in graph[name]:
            visit(target)
        visiting.remove(name)
        visited.add(name)

    for name in graph:
        visit(name)

    addresses = []
    for node in private_nodes:
        if node["type"] == "ss" or is_lightsail_node(node):
            try:
                address = ipaddress.ip_address(node["server"])
            except ValueError:
                continue  # Domain names remain governed by the source's DNS/routing policy.
            addresses.append(f"{address}/{address.max_prefixlen}")
    if addresses:
        provider = config["rule-providers"].setdefault("direct-ips", {
            "type": "inline", "behavior": "ipcidr", "payload": [],
        })
        if (provider.get("type") != "inline" or provider.get("behavior") != "ipcidr"
            or not isinstance(provider.get("payload"), list)):
            raise ConfigError("私有节点地址需要 direct-ips 使用 inline/ipcidr 列表")
        for address in addresses:
            if address not in provider["payload"]:
                provider["payload"].append(address)
        direct_rule = "RULE-SET,direct-ips,DIRECT,no-resolve"
        if direct_rule not in config["rules"]:
            config["rules"].insert(1, direct_rule)


def check_private_paths(node_paths, output_dir):
    if output_dir is None:
        raise ConfigError("单独下载脚本时，使用私有节点参数还需指定私有 --output-dir")
    if isinstance(node_paths, Path):
        node_paths = [node_paths]
    checked = {output_dir.absolute(), output_dir.resolve()}
    for node_path in node_paths:
        if node_path is not None:
            checked.update({node_path.absolute(), node_path.resolve()})
    for path in checked:
        for folder in (path, *path.parents):
            if folder.name.casefold() in {"static", "public"} and (folder.parent / "hugo.toml").is_file():
                raise ConfigError("私有节点与产物必须保存在站点 static 和 public 目录之外")


def merge(base, patch):
    """Mappings merge recursively; scalars and arrays replace as a whole."""
    result = copy.deepcopy(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def local_services(source, config=None):
    services = source["local-services"]
    if not isinstance(services, dict) or set(services) != {"domains", "ipv6-prefixes"}:
        raise ConfigError("local-services 需要 domains 与 ipv6-prefixes 两个列表")
    domains, prefixes = [], []
    for key in ("domains", "ipv6-prefixes"):
        if not isinstance(services[key], list) or any(not isinstance(v, str) for v in services[key]):
            raise ConfigError(f"local-services.{key} 必须是字符串列表")
    for value in services["domains"]:
        domain = value.rstrip(".").lower()
        if len(domain) > 253 or any(
            not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in domain.split(".")
        ):
            raise ConfigError("local-services.domains 仅接受完整域名，不接受 URL、通配符或规则文本")
        protected_config = source["common"] if config is None else config
        protected_domains = protected_config["rule-providers"]["ai-clean-domains"]["payload"]
        if any(domain == d.removeprefix("+.") or
               (d.startswith("+.") and domain.endswith("." + d[2:])) for d in protected_domains):
            raise ConfigError("local-services.domains 不能将 ai-clean-domains 中的保护域名设为直连")
        if domain not in domains:
            domains.append(domain)
    for value in services["ipv6-prefixes"]:
        try:
            network = ipaddress.IPv6Network(value, strict=True)
        except ValueError:
            raise ConfigError("local-services.ipv6-prefixes 必须是合法且不含主机位的 IPv6 网络前缀") from None
        if network.prefixlen == 0:
            raise ConfigError("禁止使用 ::/0 绕过所有 IPv6")
        # 固定 IPv4-mapped IPv6 的点分形式，保持跨 Python 版本产物一致。
        mapped = network.network_address.ipv4_mapped
        prefix = f"::ffff:{mapped}/{network.prefixlen}" if mapped is not None else str(network)
        if prefix not in prefixes:
            prefixes.append(prefix)
    rules = [f"DOMAIN,{v},DIRECT" for v in domains]
    rules.extend(f"IP-CIDR6,{v},DIRECT,no-resolve" for v in prefixes)
    return rules, prefixes


def validate_clean_ip_dns(dns_policy, policy_key, group_name, message):
    resolvers = dns_policy.get(policy_key)
    if (not isinstance(resolvers, list) or not resolvers
        or any(not isinstance(resolver, str) or resolver.partition("#")[2].split("&")[0] != group_name
               or not {"disable-ipv6=true", "disable-qtype-65=true"}.issubset(resolver.partition("#")[2].split("&"))
               for resolver in resolvers)):
        raise ConfigError(message)


def validate_config(config, name):
    if "tokyo-relay" in config:
        raise ConfigError("tokyo-relay 应写在源配置顶层或 clients.<平台> 下，与 config 同级")
    if "desktop-policy" in config or "windows-policy" in config:
        raise ConfigError("desktop-policy 只能写在 clients.verge 下，与 config 同级")
    for key in ("dns", "sniffer", "proxy-providers", "rule-providers"):
        if not isinstance(config.get(key), dict):
            raise ConfigError(f"{name}: {key} 必须是映射")
    for key in ("proxy-providers", "rule-providers"):
        if any(not isinstance(value, dict) for value in config[key].values()):
            raise ConfigError(f"{name}: {key} 中每个 provider 必须是映射")
    if (LEGACY_PROCESS_PROVIDER in config["rule-providers"]
        or any(LEGACY_PROCESS_PROVIDER in rule for rule in (config.get("rules") if isinstance(config.get("rules"), list) else ()))):
        raise ConfigError(
            f"{name}: {LEGACY_PROCESS_PROVIDER} 已迁移为 {PROCESS_PROVIDER} 与 sub-rules.{PROCESS_SUB_RULE_NAME}，请同步更新源配置"
        )
    for key in (PROCESS_PROVIDER, "ai-clean-domains"):
        provider = config["rule-providers"].get(key)
        if not isinstance(provider, dict) or not isinstance(provider.get("payload"), list) or any(
            not isinstance(value, str) for value in provider["payload"]
        ):
            raise ConfigError(f"{name}: rule-providers.{key} 需要字符串 payload 列表")
    ai_domains = config["rule-providers"]["ai-clean-domains"]
    if ai_domains.get("type") != "inline" or ai_domains.get("behavior") != "domain" or not ai_domains["payload"] or any(
        not domain.strip() for domain in ai_domains["payload"]
    ):
        raise ConfigError(f"{name}: ai-clean-domains 需要非空的 inline/domain 字符串集合")
    groups = config.get("proxy-groups")
    if not isinstance(groups, list) or any(not isinstance(group, dict) or not isinstance(group.get("name"), str) for group in groups):
        raise ConfigError(f"{name}: proxy-groups 必须是具名策略组列表")
    names = [group["name"] for group in groups]
    if len(names) != len(set(names)) or not {"日本节点自动选择", "美国节点自动选择", "自动选择", "节点选择"}.issubset(names):
        raise ConfigError(f"{name}: 策略组名称不能重复，且必须包含节点选择与自动测速组")
    if config.get("mixed-port") != 7893 or config.get("mode") != "rule":
        raise ConfigError(f"{name}: 当前示例要求 mixed-port: 7893 与 mode: rule")
    if config.get("ipv6") is not True or config.get("dns", {}).get("ipv6") is not True:
        raise ConfigError(f"{name}: 必须保留全局和 DNS 的 IPv6")
    rules = config.get("rules")
    if not isinstance(rules, list) or not rules or any(not isinstance(rule, str) for rule in rules) or rules[0] != IPV6_GUARD or rules[-1] != "MATCH,REJECT":
        raise ConfigError(f"{name}: 必须保留首条 AI IPv6 限制与末尾拒绝兜底")
    # 在按客户端裁剪进程规则之前校验共享策略，覆盖关闭进程查询的网关。
    # 旧版 schema-version: 1 源没有 AI纯净出口组，仍允许使用节点选择。
    has_ai_group = "AI纯净出口" in names
    sub_rules = config.get("sub-rules")
    for triggers, sub_rule_name, expected in (
        ((*AI_RULES, AI_PORT_RULE), AI_SUB_RULE_NAME, AI_CLEAN_SUB_RULES if has_ai_group else LEGACY_AI_CLEAN_SUB_RULES),
        ((PROCESS_RULE,), PROCESS_SUB_RULE_NAME, PROCESS_SUB_RULES if has_ai_group else LEGACY_PROCESS_SUB_RULES),
    ):
        if any(rule in rules for rule in triggers):
            if not isinstance(sub_rules, dict) or sub_rules.get(sub_rule_name) != list(expected):
                raise ConfigError(f"{name}: sub-rules.{sub_rule_name} 与保护策略不一致")
    dns_policy = config["dns"].get("nameserver-policy", {})
    if not isinstance(dns_policy, dict):
        raise ConfigError(f"{name}: dns.nameserver-policy 必须是映射")
    if has_ai_group:
        validate_clean_ip_dns(
            dns_policy,
            "rule-set:ai-clean-domains",
            "AI纯净出口",
            f"{name}: AI 域名 DNS 必须经 AI纯净出口组并过滤 AAAA / HTTPS",
        )
    if (any(marker in config["rule-providers"] or marker in names for marker in LEGACY_SERVICE_MARKERS)
        or any(marker in key for key in dns_policy for marker in LEGACY_SERVICE_MARKERS)
        or any(marker in rule for rule in rules for marker in LEGACY_SERVICE_MARKERS)):
        raise ConfigError(f"{name}: service-clean-domains / 服务纯净出口已合并，请将其域名移入 ai-clean-domains 并删除相关组、DNS 和规则")
    providers = config.get("proxy-providers", {})
    for provider in providers.values():
        if provider.get("type") == "http":
            try:
                url = urlsplit(provider.get("url", ""))
                valid = url.scheme in ("http", "https") and bool(url.hostname)
            except (TypeError, ValueError):
                valid = False
            if not valid:
                raise ConfigError(f"{name}: 节点订阅需要合法 HTTP(S) 地址")
            # 未指定下载出口时，Mihomo 会按规则路由订阅请求，可能命中空组的 REJECT。
            proxy = provider.get("proxy")
            if not isinstance(proxy, str) or not proxy.strip():
                raise ConfigError(f"{name}: HTTP 节点订阅必须显式设置 proxy（本示例使用 DIRECT），避免首次下载依赖空策略组")


def adapt_direct_processes(config, enabled, name):
    """Keep one native rule-set reference, or remove both it and its provider."""
    providers = config["rule-providers"]
    provider = providers.get("direct-processes")
    if "direct-processes" in providers and (
        not isinstance(provider, dict) or provider.get("type") != "inline"
        or provider.get("behavior") != "classical" or not isinstance(provider.get("payload"), list)
        or any(not isinstance(value, str) or not value.strip() for value in provider["payload"])
    ):
        raise ConfigError(f"{name}: direct-processes 需要 inline/classical 集合及字符串 payload 列表")
    if not enabled or provider is None or not provider["payload"]:
        providers.pop("direct-processes", None)
        config["rules"] = [rule for rule in config["rules"] if rule != DIRECT_PROCESS_RULE]
        return
    if config.get("find-process-mode") == "off":
        raise ConfigError(f"{name}: direct-processes 需要开启进程查询")
    ordered_rules = (
        *AI_RULES, PROCESS_RULE,
        "GEOIP,private,DIRECT,no-resolve", "GEOSITE,cn,DIRECT",
        DIRECT_PROCESS_RULE, "MATCH,节点选择",
    )
    try:
        positions = [config["rules"].index(rule) for rule in ordered_rules]
    except ValueError:
        raise ConfigError(f"{name}: 进程直连补充需要保留 AI、进程保护、私网、国内域名及默认代理规则") from None
    if config["rules"].count(DIRECT_PROCESS_RULE) != 1 or positions != sorted(positions):
        raise ConfigError(f"{name}: direct-processes 必须只引用一次，位于国内域名规则之后、默认代理之前")


GROUP_KEY_ORDER = (
    "name", "type", "url", "interval", "timeout", "expected-status",
    "tolerance", "max-failed-times", "lazy", "proxies", "use",
    "exclude-type", "filter", "exclude-filter", "empty-fallback",
)


def apply_probe_defaults(config):
    """Propagate shared probe defaults from airport.health-check to proxy-groups."""
    hc = config["proxy-providers"].get("airport", {}).get("health-check", {})
    if not isinstance(hc, dict):
        return
    normalized = []
    for group in config["proxy-groups"]:
        updated = copy.deepcopy(group)
        if "url" not in updated and hc.get("url"):
            updated["url"] = hc["url"]
        group_type = updated.get("type")
        if group_type == "url-test":
            for key in ("interval", "timeout", "expected-status"):
                if key not in updated and key in hc:
                    updated[key] = hc[key]
            updated.setdefault("max-failed-times", 3)
        elif group_type == "fallback":
            if "expected-status" not in updated and "expected-status" in hc:
                updated["expected-status"] = hc["expected-status"]
            updated.setdefault("max-failed-times", 3)
        ordered = {k: updated[k] for k in GROUP_KEY_ORDER if k in updated}
        for k, v in updated.items():
            if k not in ordered:
                ordered[k] = v
        normalized.append(ordered)
    config["proxy-groups"] = normalized


def migrate_node_references(config, nodes, aliases):
    """Rewrite references to renamed private nodes in the merged client config."""
    def replace_field(mapping, key):
        value = mapping.get(key)
        if isinstance(value, str) and value in aliases:
            mapping[key] = aliases[value]

    for node in nodes:
        replace_field(node, "dialer-proxy")
    for group in config["proxy-groups"]:
        if "proxies" in group:
            group["proxies"] = [aliases.get(target, target) for target in group["proxies"]]
        replace_field(group, "empty-fallback")
    for entry in [*(config.get("listeners") or []), *config["proxy-providers"].values(), *config["rule-providers"].values()]:
        replace_field(entry, "proxy")
    for rules in (config["rules"], *(config.get("sub-rules") or {}).values()):
        for index, rule in enumerate(rules):
            fields = rule.split(",")
            if fields[0].strip().upper() == "SUB-RULE":
                continue  # Its target is a sub-rule name, not a proxy.
            target = len(fields) - 1
            while target > 0 and fields[target].strip() in ("no-resolve", "src"):
                target -= 1
            old = fields[target].strip()
            if target > 0 and old in aliases:
                fields[target] = fields[target].replace(old, aliases[old])
                rules[index] = ",".join(fields)

    # Resolver URLs can select an outbound with #name&option=value.
    def resolver(value):
        if isinstance(value, list):
            return [resolver(item) for item in value]
        if not isinstance(value, str) or "#" not in value:
            return value
        url, fragment = value.split("#", 1)
        return url + "#" + "&".join(aliases.get(part, part) for part in fragment.split("&"))

    dns = config["dns"]
    for key in ("nameserver", "default-nameserver", "fallback", "direct-nameserver", "proxy-server-nameserver"):
        if key in dns:
            dns[key] = resolver(dns[key])
    for key in ("nameserver-policy", "proxy-server-nameserver-policy"):
        if isinstance(dns.get(key), dict):
            dns[key] = {domain: resolver(value) for domain, value in dns[key].items()}


def build_config(source, name, lightsail_nodes=None, isp_node=None, us_isp_node=None):
    client = source["clients"][name]
    config = merge(source["common"], client["config"])
    validate_config(config, name)
    apply_probe_defaults(config)
    resolved = resolve_private_nodes(lightsail_nodes, isp_node)
    us_node = us_isp_route(us_isp_node) if us_isp_node is not None else None
    if us_node is not None:
        if any(node["name"] == US_ISP for node in resolved):
            raise ConfigError(f"美国 ISP 与节点 {US_ISP} 重名；请移除 node.yaml 中的旧副本")
        if isp_node is not None and isp_node.get("type") != "http":
            raise ConfigError("双国 ISP 配置需要新加坡和美国节点都使用 HTTP 代理")
        if isp_node is not None and all(isp_node.get(key) == us_node.get(key) for key in ISP_FIELDS):
            raise ConfigError("新加坡和美国 ISP 的连接参数完全相同；请核对两份线路的网关或认证参数")
    if resolved or isp_node is not None or us_node is not None:
        group = next((g for g in config["proxy-groups"] if g["name"] == "AI纯净出口"), None)
        if group is None or group.get("type") != "select" or group.get("proxies") != ["节点选择"]:
            raise ConfigError(f"{name}: 源配置必须包含 AI纯净出口 select 组，公有版候选为节点选择")
        proxies = config.setdefault("proxies", [])
        if not isinstance(proxies, list) or any(not isinstance(p, dict) for p in proxies):
            raise ConfigError(f"{name}: proxies 必须为节点列表")
        # An explicitly defined node or group that uses a legacy name retains its identity.
        source_names = {p.get("name") for p in proxies + config["proxy-groups"]}
        aliases = {}
        has_singapore = any(node["name"] == SINGAPORE_LIGHTSAIL for node in resolved)
        for item in resolved:
            if not has_singapore and item["name"] in LEGACY_LIGHTSAIL_NAMES and item["name"] not in source_names:
                item["name"] = SINGAPORE_LIGHTSAIL
                has_singapore = True
        explicit_names = source_names | {node["name"] for node in resolved}
        if has_singapore:
            for old_name in LEGACY_LIGHTSAIL_NAMES:
                if old_name not in explicit_names:
                    aliases[old_name] = SINGAPORE_LIGHTSAIL
        if isp_node is not None:
            isp_node = {**isp_node, "name": SINGAPORE_ISP}
            if "ISP" not in explicit_names:
                aliases["ISP"] = SINGAPORE_ISP
        private_nodes = [*resolved, *(n for n in (isp_node, us_node) if n is not None)]
        migrate_node_references(config, proxies + private_nodes, aliases)
        selector = next(g for g in config["proxy-groups"] if g["name"] == "节点选择")
        group_proxies = selector.setdefault("proxies", [])
        if "AI纯净出口" not in group_proxies:
            insert_at = group_proxies.index("自动选择") + 1 if "自动选择" in group_proxies else 0
            group_proxies.insert(insert_at, "AI纯净出口")
        relay = client.get("tokyo-relay", source.get("tokyo-relay"))
        add_private_choices(config, private_nodes, resolved, isp_node, us_node, relay)
    if name == "openclash":
        if client["process-rules"]:
            raise ConfigError("openclash: 网关配置必须关闭终端进程规则")
        validate_openclash_general(client["general"])
    if not client["process-rules"]:
        config["rule-providers"].pop(PROCESS_PROVIDER, None)
        config["rules"] = [rule for rule in config["rules"] if f"RULE-SET,{PROCESS_PROVIDER}" not in rule]
        sub_rules = config.get("sub-rules")
        if isinstance(sub_rules, dict):
            sub_rules.pop(PROCESS_SUB_RULE_NAME, None)
            if not sub_rules:
                config.pop("sub-rules", None)
        config["find-process-mode"] = "off"
    listeners = config.get("listeners")
    has_ai_port = isinstance(listeners, list) and any(
        isinstance(item, dict) and item.get("port") == AI_PORT for item in listeners
    )
    if not has_ai_port:
        # 同时兼容旧模板中分开写的 AND 和 IN-PORT 规则。
        config["rules"] = [rule for rule in config["rules"] if f"IN-PORT,{AI_PORT}" not in rule]
    adapt_direct_processes(config, client["process-rules"], name)
    direct_rules, _ = local_services(source, config)
    config["rules"][1:1] = direct_rules
    direct_dns = config["dns"].get("direct-nameserver")
    if direct_dns:
        policy = config["dns"].setdefault("nameserver-policy", {})
        for rule in direct_rules:
            if rule.startswith("DOMAIN,") and rule.endswith(",DIRECT"):
                domain = rule.split(",", 2)[1]
                policy.setdefault(domain, copy.deepcopy(direct_dns))
    return config


def validate_openclash_general(general):
    if not isinstance(general, dict) or any(
        k not in OPENCLASH_GENERAL_KEYS or not isinstance(v, str) or any(c in v for c in "\r\n\0")
        for k, v in general.items()
    ):
        raise ConfigError("clients.openclash.general 仅接受本示例支持的原生 General 键及单行字符串值")
    for key, expected in {"MIXED_PORT": "7893", "PROXY_MODE": "rule", "IPV6_ENABLE": "1", "IPV6_DNS": "1", "FIND_PROCESS_MODE": "off"}.items():
        if general.get(key) != expected:
            raise ConfigError(f"clients.openclash.general.{key} 与公共配置不一致")


def dump_yaml(value):
    return yaml.safe_dump(value, allow_unicode=True, sort_keys=False, width=120)


def same_yaml_value(left, right):
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(same_yaml_value(left[k], right[k]) for k in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(same_yaml_value(a, b) for a, b in zip(left, right))
    return left == right


NODE_INSTANCE_FIELDS = frozenset({
    "name",
    "server",
    "username",
    "uuid",
    "password",
    "private-key",
    "pre-shared-key",
    "reality-opts",
    "dialer-proxy",
})


def extract_protocol_anchors(proxies, reserved_names, config):
    by_type = {}
    for node in proxies:
        if node.get("name") in reserved_names:
            continue
        proto = node.get("type")
        if not isinstance(proto, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", proto):
            continue
        by_type.setdefault(proto, []).append(node)

    shared = {}
    route_fields = {}
    for proto, group in by_type.items():
        key = f"x-{proto}"
        if key in config or key in shared:
            continue
        first, *rest = group
        if rest:
            fields = {
                field: copy.deepcopy(value)
                for field, value in first.items()
                if field != "name" and all(field in other and same_yaml_value(value, other[field]) for other in rest)
            }
        elif proto != "http":
            fields = {
                field: copy.deepcopy(value)
                for field, value in first.items()
                if field not in NODE_INSTANCE_FIELDS
            }
        else:
            continue
        # Skip trivial anchors that only repeat the protocol type.
        if len(fields) < 2:
            continue
        shared[key] = fields
        for node in group:
            route_fields[node["name"]] = fields
    return shared, route_fields


def dump_profile(config, isp_node, us_isp_node, tokyo_copies=()):
    proxies = config.get("proxies") or []
    by_name = {node["name"]: node for node in proxies}
    # A legacy clone shares its original account even if it uses another entry region.
    country_routes = {}
    if isp_node is not None and isp_node.get("type") == "http" and SINGAPORE_ISP in by_name:
        excluded = {SINGAPORE_ISP, US_ISP} if us_isp_node is not None else {SINGAPORE_ISP}
        clones = isp_clone_names(by_name[SINGAPORE_ISP], (n for n in proxies if n["name"] not in excluded))
        country_routes["sg"] = [SINGAPORE_ISP, *clones]
    if us_isp_node is not None and US_ISP in by_name:
        country_routes["us"] = [US_ISP]

    isp_shared = {}
    isp_route_fields = {}
    for country, routes in country_routes.items():
        key = f"x-isp-{country}"
        if key in config:
            raise ConfigError(f"源配置的 {key} 与生成的 ISP 国别字段冲突")
        base = by_name[routes[0]]
        fields = {key: base[key] for key in ISP_FIELDS if key in base}
        isp_shared[key] = fields
        isp_route_fields.update(dict.fromkeys(routes, fields))

    # Copies share the original anchor but must not make its UUID/server look protocol-wide.
    proto_shared, proto_route_fields = extract_protocol_anchors(proxies, set(isp_route_fields).union(tokyo_copies), config)
    if TOKYO_LIGHTSAIL in proto_route_fields:
        proto_route_fields.update(dict.fromkeys(tokyo_copies, proto_route_fields[TOKYO_LIGHTSAIL]))
    shared = {**proto_shared, **isp_shared}
    route_fields = {**proto_route_fields, **isp_route_fields}
    if not shared:
        return dump_yaml(config)

    # PyYAML generates an alias for every explicit shared mapping, including a single route.
    anchor_names = {id(fields): key[2:].replace("-", "_") for key, fields in shared.items()}
    named_nodes = {}
    merge_key = object()

    class ProfileDumper(yaml.SafeDumper):
        def represent_data(self, data):
            if data is merge_key:
                return yaml.ScalarNode("tag:yaml.org,2002:merge", "<<")
            node = super().represent_data(data)
            if id(data) in anchor_names:
                named_nodes[node] = anchor_names[id(data)]
            return node

        def generate_anchor(self, node):
            if node in named_nodes:
                return named_nodes[node]
            return super().generate_anchor(node)

    formatted = []
    for node in proxies:
        common = route_fields.get(node["name"])
        if common is not None:
            local = {key: value for key, value in node.items() if key not in common and key != "name"}
            node = {"name": node["name"], merge_key: common, **local}
        formatted.append(node)
    body = {key: value for key, value in config.items() if key != "proxies"}
    document = {**body, **shared, "proxies": formatted}
    return yaml.dump(document, Dumper=ProfileDumper, allow_unicode=True, sort_keys=False, width=120)


def render_private_fallbacks(config, config_yaml, source_proxy_names):
    groups = {group["name"]: group for group in config["proxy-groups"]}
    ai_group = groups.get("AI纯净出口")
    if ai_group is None or not ai_group.get("proxies"):
        return config_yaml  # Earlier sources can omit this group or use only a provider.
    candidates = [
        node["name"] for node in config.get("proxies") or []
        if node["name"] not in source_proxy_names and is_lightsail_node(node)
    ]
    # 节点选择已包含 AI纯净出口，备用项使用自动选择以避免循环引用。
    candidates.append("自动选择")
    inactive = [name for name in candidates if name not in ai_group["proxies"]]
    if not inactive:
        return config_yaml
    # 使用 YAML 序列化名称，使含空格、井号等字符的节点也可以直接取消注释。
    comments = "".join("  # " + line + "\n" for line in dump_yaml(inactive).splitlines())
    active = "".join("  " + line + "\n" for line in dump_yaml({"proxies": ai_group["proxies"]}).splitlines())
    group_yaml = dump_yaml([ai_group])
    return config_yaml.replace(group_yaml, group_yaml.replace(active, active + comments, 1), 1)


def generate(source, platforms, lightsail_nodes=None, isp_node=None, us_isp_node=None):
    outputs = {}
    for name in platforms:
        source_proxy_names = {
            p.get("name")
            for p in (source["common"].get("proxies") or []) + (source["clients"][name]["config"].get("proxies") or [])
        }
        config = build_config(source, name, lightsail_nodes, isp_node, us_isp_node)
        description = {
            "verge": "# Clash Verge：导入本地配置，确认 TUN/IPv6 开启且 DNS 覆写关闭。\n",
            "cmfa": "# CMFA：导入本地配置；VPN 授权及网络 IPv6/访问控制仍需客户端设置。\n",
            "openclash": "# OpenClash：导入此完整配置，并启用同次生成、仅关联此配置的原生 .conf 模块。\n",
        }[name]
        tun = config.get("tun")
        core_version = "1.19.33" if isinstance(tun, dict) and tun.get("dns-mode") else "1.19.28"
        copies = ()
        if lightsail_nodes and any(
                g["name"] == "AI纯净出口" and TOKYO_RELAY in g["proxies"] for g in config["proxy-groups"]):
            copies = TOKYO_DIALERS.keys()
        config_yaml = dump_profile(config, isp_node, us_isp_node, copies)
        if lightsail_nodes or isp_node is not None or us_isp_node is not None:
            config_yaml = render_private_fallbacks(config, config_yaml, source_proxy_names.union(copies))
        config_text = HEADER + description + f"# 需要 Mihomo v{core_version}+；机场仅供应节点。\n" + config_yaml
        outputs[CLIENT_FILES[name]] = config_text
        if name == "openclash":
            # 原生模块补齐客户端运行参数；不执行自定义部署代码。
            general = "\n".join(f"{key}={value}" for key, value in source["clients"][name]["general"].items())
            patch = {
                "sniffer!": config["sniffer"],
                "dns": {
                    "proxy-server-nameserver-policy!": config["dns"].get("proxy-server-nameserver-policy", {}),
                },
            }
            if config.get("listeners"):
                patch["listeners!"] = config["listeners"]
            profile = CLIENT_FILES[name]
            outputs[Path(profile).with_suffix(".conf").name] = (
                HEADER + f"# OpenClash 原生兼容模块，仅关联 {profile} 后启用。\n"
                + "# General 覆盖当前运行参数；YAML 恢复共同嗅探和节点 DNS 策略，保留插件 DNS 监听。\n"
                + "[General]\n" + general + "\n\n[YAML]\n" + dump_yaml(patch)
            )
    return outputs


def repository_root(directory):
    root = directory.parent.parent.parent
    if directory == root / "static/examples/clash" and (root / "hugo.toml").is_file():
        return root
    return None


def generation_paths(directory, args):
    if args.public:
        if args.isp_node is not None or args.isp_us_node is not None:
            raise ConfigError("--public 不能与 --isp-node 或 --isp-us-node 同时使用")
        return None, None, None, None, args.output_dir or directory

    node_path, isp_path, output_dir = args.lightsail_node, args.isp_node, args.output_dir
    us_path = args.isp_us_node
    subscription = None
    root = repository_root(directory)
    if root is not None:
        private = root / ".config/lightsail"
        # Preserve existing Lightsail/ISP defaults; do not add new private inputs
        # to a caller that already selects a custom source or primary node.
        use_us_default = args.source is None and node_path is None and isp_path is None
        if use_us_default and us_path is None and (private / "airport.url").exists():
            subscription = private / "airport.url"
        if node_path is None:
            node_path = private / "node.yaml"
            if not node_path.is_file():
                raise ConfigError(f"缺少默认私有节点 {node_path}；用 --lightsail-node 指定节点，或用 --public 生成无 Lightsail 的配置")
        if isp_path is None and (private / "isp.yaml").is_file():
            isp_path = private / "isp.yaml"
        if use_us_default and us_path is None and (private / "isp-us.yaml").is_file():
            us_path = private / "isp-us.yaml"
        output_dir = output_dir or private / "profiles"
    if any(path is not None for path in (node_path, isp_path, us_path)):
        check_private_paths([node_path, isp_path, us_path, subscription], output_dir)
    return node_path, isp_path, us_path, subscription, output_dir or directory


def write_atomic(target, value, *, preserve_mode=False):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=target.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(value)
        if preserve_mode:
            temporary.chmod(target.stat().st_mode & 0o777)
        os.replace(temporary, target)
    finally:
        if temporary and temporary.exists():
            temporary.unlink()


class DesktopUnavailable(RuntimeError):
    """A standalone generator or a non-desktop host can still produce profiles."""


def apply_desktop_policy(source, action="apply"):
    directory = Path(__file__).resolve().parent
    root = repository_root(directory)
    if root is None or not (root / "scripts/clash_policy/__init__.py").is_file():
        raise DesktopUnavailable("需要完整仓库中的 scripts/clash_policy 模块")
    if "desktop-policy" not in source["clients"]["verge"]:
        raise DesktopUnavailable("请将源文件更新至包含 clients.verge.desktop-policy 的版本")
    if sys.platform == "darwin":
        platform = "macOS"
    elif sys.platform == "win32" or (sys.platform.startswith("linux") and
                                    (os.environ.get("WSL_DISTRO_NAME") or "microsoft" in os.uname().release.lower())):
        platform = "Windows"
    else:
        raise DesktopUnavailable("仅支持 Windows、WSL 和 macOS")

    # Resolve the backend from the generator's own checkout, never from --source.
    sys.path.insert(0, str(root))
    try:
        from scripts.clash_policy import run
        if platform == "macOS":
            from scripts.clash_policy.mac_verge import Mac as Host
        else:
            from scripts.clash_policy.windows import Windows as Host
    finally:
        sys.path.pop(0)
    print(f"核对 {platform} 本机策略")
    if run(action, desktop_policy(source), Host()):
        raise RuntimeError("本机设置与源策略不一致")


def publish_profiles(repo):
    """Only use the publisher from this checkout, independent of the working directory."""
    publisher = repo / ".agents/skills/deploy-clash-subscription/scripts/deploy.py"
    if not publisher.is_file():
        raise ConfigError("缺少 deploy-clash-subscription，请使用完整仓库")
    print("正在核对并发布三端自用配置到 Lightsail-Tokyo…", flush=True)
    subprocess.run([sys.executable, "-B", str(publisher), "publish"], cwd=repo, check=True)


def main(argv=None):
    directory = Path(__file__).resolve().parent
    repo = repository_root(directory)
    parser = argparse.ArgumentParser(
        description="仓库默认生成三端自用配置并发布到东京，在 Windows、WSL 或 macOS 上应用本机策略。",
        epilog="默认路径按脚本位置定位；命令行传入的相对路径按当前工作目录解析。单独下载脚本时默认生成无私有节点的配置。",
    )
    parser.add_argument("--source", type=Path, help="唯一源 YAML，默认脚本旁 routing.yaml；显式源不自动加载美国 ISP")
    parser.add_argument("--platform", choices=["all", *CLIENT_FILES], default="all", help="目标客户端，默认 all")
    parser.add_argument("--output-dir", type=Path, help="产物目录；仓库私有版默认 .config/lightsail/profiles，公开版默认脚本目录")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--lightsail-node", type=Path, help="私有 Lightsail/Clash 节点文件（单节点或节点列表），仓库内默认 .config/lightsail/node.yaml")
    mode.add_argument("--public", action="store_true", help="生成不注入私有节点的配置")
    parser.add_argument("--isp-node", type=Path, help="可选私有 ISP 节点文件，仓库内存在 .config/lightsail/isp.yaml 时自动启用")
    parser.add_argument("--isp-us-node", type=Path, help="美国 HTTP ISP 参数。仓库默认调用自动读取可选的 .config/lightsail/isp-us.yaml")
    parser.add_argument("--refresh-voice-ips", action="store_true",
                        help="从 OpenAI 同步 ChatGPT Voice / Skydive 地址，替换源 YAML 同步区并生成配置；配合 --check 仅在线核对")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--apply", dest="apply", action="store_true", default=None,
                        help="生成 Verge 时应用本机 TUN 和 WebRTC 策略（仓库内默认启用，显式指定时要求支持该平台）")
    action.add_argument("--no-apply", dest="apply", action="store_false", help="跳过本机策略，仍按发布选项处理订阅")
    action.add_argument("--check", action="store_true", help="只检查生成产物与源是否一致，不改文件或本机设置")
    action.add_argument("--check-policy", action="store_true", help="只检查本机 TUN 和 WebRTC 策略，不生成配置")
    publication = parser.add_mutually_exclusive_group()
    publication.add_argument("--publish", dest="publish", action="store_true", default=None,
                             help="发布到已部署的东京订阅服务（仓库默认输入、输出和全部平台时自动启用）")
    publication.add_argument("--no-publish", dest="publish", action="store_false",
                             help="不发布订阅。只生成文件时同时加 --no-apply")
    args = parser.parse_args(argv)
    # Evaluate the user's explicit choices before expanding default paths.
    can_publish = (repo is not None and not args.public and args.platform == "all"
                   and not args.check and not args.check_policy
                   and all(path is None for path in (args.source, args.output_dir, args.lightsail_node,
                                                      args.isp_node, args.isp_us_node)))
    if args.publish and not can_publish:
        parser.error("--publish 仅支持仓库内默认输入和输出的三端个人配置，不能用于检查、公开版或单端生成")
    if args.check_policy:
        if args.refresh_voice_ips or args.platform not in ("all", "verge"):
            parser.error("--check-policy 只检查桌面策略，不能与地址刷新或非桌面平台合用")
        try:
            apply_desktop_policy(load_source(args.source or directory / "routing.yaml"), "check")
            return 0
        except (ValueError, OSError, RuntimeError, ImportError) as error:
            print(f"本机策略检查失败，{error}", file=sys.stderr)
            return 1
    try:
        node_path, isp_path, us_path, subscription, output_dir = generation_paths(directory, args)
        args.source = args.source or directory / "routing.yaml"
        nodes = load_lightsail_nodes(node_path) if node_path is not None else None
        isp = load_isp_node(isp_path) if isp_path is not None else None
        us_isp = read_private_yaml(us_path) if us_path is not None else None
        inputs = {args.source.resolve()}
        for private_path in (node_path, isp_path, us_path, subscription):
            if private_path is not None:
                inputs.add(private_path.resolve())
        source_update = None
        if args.refresh_voice_ips:
            source_path = args.source.resolve()
            original = source_path.read_bytes()
            updated = refresh_voice_ips(original.decode("utf-8"))
            source = parse_source(updated)
            if updated.encode("utf-8") != original:
                source_update = updated
        else:
            source = load_source(args.source)
        if subscription is not None:
            apply_private_subscription(source, subscription)
        platforms = list(CLIENT_FILES) if args.platform == "all" else [args.platform]
        outputs = generate(source, platforms, nodes, isp, us_isp)
        # Reject all source/output collisions before touching any output file.
        if any((output_dir / name).resolve() in inputs for name in outputs):
            raise ConfigError("输出文件不能覆盖源配置或私有节点")
        if args.refresh_voice_ips and source_path.read_bytes() != original:
            raise ConfigError("同步期间源配置已改变，请重新运行")
        if args.check:
            stale = [name for name, value in outputs.items() if not (output_dir / name).exists() or (output_dir / name).read_text(encoding="utf-8") != value]
            if source_update is not None:
                print(f"需要同步 ChatGPT Voice 地址：{args.source}", file=sys.stderr)
            for name in stale:
                print(f"需要重新生成：{output_dir / name}", file=sys.stderr)
            if stale or source_update is not None:
                return 1
            print(f"检查通过：{len(outputs)} 个产物与源配置一致")
            return 0
        output_dir.mkdir(mode=0o700 if any(path is not None for path in (node_path, isp_path, us_path)) else 0o777, parents=True, exist_ok=True)
        if source_update is not None:
            write_atomic(source_path, source_update, preserve_mode=True)
            print(f"已同步 ChatGPT Voice 地址：{args.source}")
        for name, value in outputs.items():
            target = output_dir / name
            write_atomic(target, value)
            print(f"已生成：{target}")
    except (ConfigError, OSError) as error:
        print(f"生成失败：{error}", file=sys.stderr)
        return 1

    if "verge" in platforms and args.apply is not False:
        try:
            apply_desktop_policy(source)
        except DesktopUnavailable as error:
            print(f"配置已生成，未应用本机策略。{error}。", file=sys.stderr)
            if args.apply is True:
                return 1
        except (ValueError, OSError, RuntimeError, ImportError) as error:
            print(f"配置已生成，本机策略应用未完成。{error}", file=sys.stderr)
            return 1
    if can_publish and args.publish is not False:
        try:
            publish_profiles(repo)
        except (ConfigError, OSError, subprocess.CalledProcessError) as error:
            print(f"本地配置已生成，订阅发布未完成。{error}。仅需本地配置可加 --no-publish。", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.exit(main())
