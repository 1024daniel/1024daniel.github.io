// 只对使用当前东京配置的 Clash Verge 订阅启用。不会自动切换节点。
function main(config) {
  const proxies = config.proxies || [];
  const groups = config["proxy-groups"] || [];
  const ai = groups.find(g => g.name === "AI纯净出口" && g.type === "select");
  if (!ai || !Array.isArray(ai.proxies) ||
      !proxies.some(p => p.name === "Lightsail-Tokyo" && p.type === "vless")) {
    throw new Error("没有找到原始东京节点和 AI纯净出口，请检查选用的订阅。");
  }
  const name = "Lightsail-Tokyo-移动试用";
  const existing = proxies.find(p => p.name === name);
  if (groups.some(g => g.name === name) || (existing &&
      (existing.type !== "http" || existing.server !== "127.0.0.1" ||
       existing.port !== 17893 || existing["dialer-proxy"]))) {
    throw new Error("移动试用名称已被占用，保留原配置。");
  }
  if (!existing) {
    proxies.push({name: name, type: "http", server: "127.0.0.1", port: 17893, udp: false});
  }
  if (!ai.proxies.includes(name)) {
    ai.proxies.push(name);
  }
  return config;
}
