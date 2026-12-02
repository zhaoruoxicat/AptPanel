# AptPanel

AptPanel 是面向 Ubuntu Server 的轻量级 HTTPS 管理面板，支持资源监控、APT 软件管理、网站配置和证书管理。phpMyAdmin 和 Copyparty 可按需启用。

## 安装与首次启动

获取 `.deb` 安装包后，在服务器上执行：

```bash
sudo apt install ./aptpanel_0.5.3_all.deb
read -r -p "请输入浏览器实际访问的服务器 IP：" aptpanel_access_ip && sudo aptpanel init --address 0.0.0.0 --access-ip "$aptpanel_access_ip" --port 8443
aptpanel status
sudo aptpanel show-url
```

从公网访问时，输入云控制台显示的公网 IPv4。若只通过内网访问，则输入浏览器能访问的服务器内网 IP。首次初始化会提示设置管理员用户名和密码，完成后自动启用并启动面板。

确认服务显示 `active (running)` 后，打开 `sudo aptpanel show-url` 输出的 HTTPS 地址。默认使用自签名证书，浏览器可能提示证书不受信任。云服务器需要在安全组中允许管理 IP 访问 TCP 8443。

如果初始化完成后服务仍为 `inactive`，运行 `sudo aptpanel start`。如果显示 `failed`，运行 `sudo journalctl -u aptpanel.service -n 50 --no-pager` 查看原因。

## 从源码构建

```bash
python3 packaging/build_deb.py
```

安装包生成在 `dist/`。更多功能和部署选项见[开发文档](AptPanel_开发需求与架构设计_v1.3.md)。

## 许可证

[0BSD](LICENSE)，允许任意用途，无需署名或保留许可证声明。
