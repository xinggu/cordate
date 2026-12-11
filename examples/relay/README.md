# 自建中继配置

这是独立 `iroh-relay` 服务的配置示例，研究框架仍为 Python。先按官方文档安装与客户端兼容的 relay 版本，替换域名/邮箱和证书目录，然后运行：

```bash
iroh-relay -c config.example.toml
```

各研究节点在 `deployment.network.iroh` 中配置 `relay_profile: custom` 和 `relay_urls: [https://你的真实域名]`。自建中继模式默认关闭公共地址发现，无需重复填写 `address_lookup: disabled`。

中继不参与科研提交或角色运行。可与中心节点同机，也可独立部署。局域网直连可以完全不部署中继。此包未在用户公网域名、TLS 与 NAT 环境上进行实测。

依据：[iroh 官方自建文档](https://docs.iroh.computer/iroh-services/relays/self-hosted)。该文档提醒部署选项可能随版本改变，应核对所安装二进制的配置文件定义。
