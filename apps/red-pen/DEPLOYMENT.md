# 红笔改稿部署

署名：学霸山丘技术团队。

应用需要单台 Linux 主机、Python 3.8 以上、可信 CA 证书和一个本地持久数据目录。可在同一主机上运行多个服务进程，但必须共享同一个目录。当前不支持独立磁盘的多实例扩容，也不承诺对象存储或任意网络盘具备文件锁语义。

## 容器方式

部署包包含 Dockerfile 和 compose.yaml。准备好 Docker Engine 后，在解压得到的 red-pen 目录执行：

```sh
cp deployment.env.example .env
chmod 600 .env
# 在本机编辑器填写 .env 中的密钥。
docker compose up -d --build
docker compose exec red-pen python scripts/doctor.py
```

服务监听主机的 127.0.0.1:8787。由已有 HTTPS 网关反向代理到该端口，并传递 X-Forwarded-Proto=https；不要把内部 HTTP 端口直接作为公开入口。生产模式禁止模拟通道，缺模型配置会明确报错。

稿件、历史版本和任务状态都在 redpen-data 命名卷。重建容器时保留此卷；不要执行带 `--volumes` 的清理操作。部署升级前停服务，再备份数据卷。回滚时使用上一个部署包和对应备份，不要让新旧状态协调实现同时写同一数据目录。

Compose 配置已通过 `docker compose config --quiet` 检查。本机本轮未启动 Docker daemon，因此容器构建尚未实测；已实测的是干净部署包中的 Python 服务、进程重启和数据恢复。

## 直接运行

通过部署平台的服务端环境变量设置下列参数，不需要上传 config.local.json：

| 参数 | 用途 |
|---|---|
| REDPEN_ENV=production | 禁止模拟结果 |
| REDPEN_NO_LOCAL_CONFIG=1 | 不读取开发机配置 |
| REDPEN_LLM_BASE_URL | OpenAI 兼容模型端点 |
| REDPEN_LLM_API_KEY | 服务端模型密钥 |
| REDPEN_LLM_MODEL | 模型名 |
| REDPEN_DATA_DIR | 本地持久目录的绝对路径 |
| HOST、PORT | 按平台要求设置监听地址和端口 |

启动命令为 `python3 server.py`。进程必须能创建子进程运行 Python 校验器，数据卷必须支持 flock、原子 rename 和 fsync。仅在平台已确认这些条件时使用此方式。

macOS 开发机若出现证书校验失败，可先核实系统 CA 文件存在，再在启动命令前设置 `SSL_CERT_FILE=/etc/ssl/cert.pem`。不要关闭 TLS 验证。

## WorkBuddy 入口的边界

本轮没有调用 WorkBuddy 发布工具，没有更新现有公开地址。它是否允许注入上述服务端变量、挂载本地持久目录，以及是否固定单台主机，仍需从该应用的实际发布设置确认。若平台只能提供临时沙箱，不能把本部署方案直接标为已满足持久化要求。

WorkBuddy 云服务提供数据库和文件存储，但对象存储不能直接替代本应用的文件锁目录。接入这种存储需要独立适配和验收，当前代码未接入。

## 上线验收

用未登录窗口交一篇新稿，确认真实模型生成、刷新后状态一致；修改后产生第二版并能回看第一版；下载报告、删除会话；另一浏览器不能访问原会话。最后在保留持久目录的情况下重启服务，检查未删除稿件和已完成批注仍在，生成中的任务能够报告中断。记录线上版本和证据后，才能说线上验收完成。
