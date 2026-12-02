# AptPanel

AptPanel 是面向 Ubuntu Server 的轻量级 HTTPS 管理面板，支持资源监控、APT 软件管理、网站配置和证书管理。phpMyAdmin 和 Copyparty 可按需启用。

## 安装与首次启动

获取 `.deb` 安装包后，在服务器上执行。

```bash
sudo apt install ./aptpanel_0.5.3_all.deb
```

安装完成后，单独复制下面这一行。出现 IP 输入提示时，输入浏览器实际访问的服务器 IP，再按回车。公网访问请输入云控制台显示的公有 IPv4，内网访问请输入可达的私有 IP。输入值只包含 IP 地址本身。命令里的引号和变量保持原样。

```bash
read -r -p '请输入浏览器访问的服务器 IP：' aptpanel_ip && if [ -n "$aptpanel_ip" ]; then sudo aptpanel init --address 0.0.0.0 --access-ip="$aptpanel_ip" --port 8443; else printf '%s\n' '未输入 IP，请重新执行本行。'; fi
```

按提示设置管理员用户名和密码。初始化成功后，面板会自动启用并启动，同时打印 HTTPS 访问地址。等终端回到命令提示符，再执行以下检查。

```bash
aptpanel status
sudo aptpanel show-url
```

确认服务显示 `active (running)` 后，打开 `sudo aptpanel show-url` 输出的 HTTPS 地址。默认使用自签名证书，浏览器可能提示证书不受信任。云服务器需要在安全组中允许管理 IP 访问 TCP 8443。

## 常用命令

| 用途 | 命令 |
| --- | --- |
| 查版本 | `aptpanel --version` |
| 查服务状态 | `aptpanel status` |
| 查访问地址 | `sudo aptpanel show-url` |
| 启动、停止、重启 | `sudo aptpanel start`、`sudo aptpanel stop`、`sudo aptpanel restart` |
| 更改监听端口，例如 9443 | `sudo aptpanel change-port 9443` |
| 查看或修改管理员用户名 | `sudo aptpanel show-username`、`sudo aptpanel change-username` |
| 重置管理员密码 | `sudo aptpanel reset-password` |
| 启用或重置两步验证 | `sudo aptpanel enable-2fa`、`sudo aptpanel reset-2fa` |
| 查看面板服务日志 | `sudo journalctl -u aptpanel.service -n 50 --no-pager` |

更改端口后，请同步调整云安全组和服务器防火墙，并用 `sudo aptpanel show-url` 确认新地址。

### 申请 HTTPS 证书

申请域名证书前，先将域名解析到服务器。下面的域名和邮箱是示例，请替换为自己的信息。

```bash
sudo aptpanel issue-domain-certificate panel.example.com --email admin@example.com
```

用公网 IP 访问面板时，可以申请公网 IP 证书。命令默认使用当前面板访问 IP。

```bash
read -r -p "请输入证书联系邮箱：" aptpanel_acme_email &&
sudo aptpanel issue-ip-certificate --email "$aptpanel_acme_email"
```

已签发的公网 IP 证书可以用 `sudo aptpanel renew-ip-certificate` 手动检查续期。

## 常见问题

### 初始化提示 IP 无效，或找不到 `config.json`

如果 `--access-ip` 提示缺少参数或 IP 无效，请重新执行首次启动中的交互式命令。如果 `sudo aptpanel show-url` 提示找不到 `/var/lib/aptpanel/config.json`，说明初始化尚未完成，请先完成初始化。普通用户查看访问地址时使用 `sudo aptpanel show-url`。

### 面板打不开，或浏览器提示证书不受信任

- 服务为 `inactive` 时，初始化成功后可运行 `sudo aptpanel start`。服务为 `failed` 时，查看上表中的服务日志。
- 服务为 `active` 时，检查访问地址，以及云安全组和服务器防火墙是否允许访问面板的 TCP 端口。默认端口为 8443。
- 默认自签名证书会触发浏览器信任提示。需要受信任的证书时，按上面的命令申请域名或公网 IP 证书。

### 公网 IP 证书提示 Certbot 版本不足，或申请失败

默认签发要求 Certbot 5.3+，使用 `--webroot` 要求 5.4+，并且需要 systemd 自动续期。使用 Certbot Snap 时，可以用以下命令查看版本和续期定时器。安装和更新方式见 [Certbot 官方文档](https://certbot.eff.org/instructions?os=snap&ws=webproduct)。

```bash
sudo /snap/bin/certbot --version
systemctl is-active snap.certbot.renew.timer
```

默认签发还要求公网 TCP 80 能到达服务器、且本机 80 端口空闲。若现有网站占用了 80 端口，可用 `--webroot` 指定它为该 IP 提供 HTTP 服务的网站根目录。

### 文件管理提示尚未安装 Copyparty

登录面板后打开「文件管理」，按页面提示下载并校验支持的 Copyparty 发行文件，再在服务器执行页面给出的安装命令。安装后刷新页面即可管理 `/var/www/`。如果提示服务不可用，用 `sudo journalctl -u aptpanel-files.service -n 50 --no-pager` 查看原因。

## 从源码构建

```bash
python3 packaging/build_deb.py
```

安装包生成在 `dist/`。更多功能和部署选项见[开发文档](AptPanel_开发需求与架构设计_v1.3.md)。

## 许可证

[0BSD](LICENSE)，允许任意用途，无需署名或保留许可证声明。
