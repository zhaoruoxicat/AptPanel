# AptPanel

AptPanel 是面向 Ubuntu Server 的轻量级 HTTPS 管理面板，支持资源监控、APT 软件管理、网站配置和证书管理。phpMyAdmin 和 Copyparty 可按需启用。

## 安装

获取 `.deb` 安装包后，在服务器上执行：

```bash
sudo apt install ./aptpanel_0.5.3_all.deb
sudo aptpanel init --address 0.0.0.0 --access-ip SERVER_IP
aptpanel show-url
```

将 `SERVER_IP` 替换为浏览器访问服务器时使用的 IP。默认端口为 `8443`。

## 从源码构建

```bash
python3 packaging/build_deb.py
```

安装包生成在 `dist/`。更多功能和部署选项见[开发文档](AptPanel_开发需求与架构设计_v1.3.md)。

## 许可证

[0BSD](LICENSE)，允许任意用途，无需署名或保留许可证声明。
