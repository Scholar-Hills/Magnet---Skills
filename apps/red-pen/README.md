# 红笔改稿

把稿子交上来，说清给谁看、希望读者做什么。模型提出逐句批注，Python 引擎核对引文与规则；通过校验后才展示红笔稿。作者自己修改，再交第二版，旧稿和旧批注仍可查看。

署名：学霸山丘技术团队。许可：MIT。

## 本机启动

需要 Python 3.8 以上，以及支持 flock 的 macOS 或 Linux 本地文件系统。服务端使用标准库，无需安装 Python 依赖。

```sh
cd apps/red-pen
PORT=8792 python3 server.py
```

模型配置使用服务端环境变量 REDPEN_LLM_BASE_URL、REDPEN_LLM_API_KEY、REDPEN_LLM_MODEL，也可在本机使用已忽略的 config.local.json。密钥不得提交或发到浏览器。默认使用已配置的真实模型；正式部署设置 REDPEN_ENV=production，模拟通道会被禁用。

需要不联网验收时，在独立临时数据目录运行 REDPEN_ALLOW_MOCK=1、REDPEN_NO_LOCAL_CONFIG=1，并清除模型环境变量。模拟结果有明确标识，不能作为真实模型质量证据。

若 macOS 的 Python 报证书校验失败，先核实系统证书文件，再使用 SSL_CERT_FILE=/etc/ssl/cert.pem 启动。不要关闭 TLS 校验。

## 使用流程

1. 粘贴文字或上传 TXT，单篇最多 20000 字。
2. 同屏填写受众、写作目的和担忧；也可选择通用标准。
3. 查看实际生成与校验阶段。初次未过可自动修正两次，仍未过则说明原因并保留稿件。
4. 点击批注与原文双向定位；未能定位的批注单独说明。桌面并排，手机交错阅读。
5. 在编辑区自行修改，提交为第二版。同一文本不会虚增版本；修改写作目的会使旧批注失效。
6. 下载原引擎生成的 HTML，或删除当前浏览器会话。

数据靠浏览器 cookie 隔离，不需要账号。清除 cookie 或换浏览器无法取回原会话。模型会收到正文和写作目的，稿件与版本存在应用服务器的数据目录，用户可以删除。

## 实现边界

- server.py 处理 HTTP、会话和生成流程；llm.py 连接模型；workspace.py 通过 CLI 调用引擎。
- engine/ 三个文件与 red-pen/scripts/ 对应文件逐字节一致，不另写一套校验规则。
- state.py 用稳定文件上的内核锁协调任务、会话和并发额度。任务终态在互斥区内判断和写入，不能被迟到阶段覆盖。
- 引擎在隔离副本生成结果。保存前再次确认任务有效；提交日志允许进程中断后保留已提交结果或恢复之前的成功结果。
- 并发最多四个任务，按会话限制生成频率。任务创建或线程启动失败会归还额度；进程退出由内核释放锁。
- 当前支持单台主机、同一个本地持久数据目录。对象存储不是文件锁目录，独立磁盘的多实例部署不在支持范围内。

生产部署、持久化、打包与回滚见 [DEPLOYMENT.md](DEPLOYMENT.md)。本轮实现和测试结果见 [DELIVERY.md](DELIVERY.md)。

## 验收

```sh
python3 tests/reliability.py
python3 tests/e2e.py
python3 tests/multiproc.py
```

浏览器验收另需 playwright-core 和 Chromium，可通过 PLAYWRIGHT_CORE、CHROME 指定现有安装：

```sh
BASE=http://127.0.0.1:8792 OUT=/tmp/redpen-shots node tests/browser.mjs
```

2026-10-30 收尾基线：可靠性 14 项、接口 196 项、多进程 29 项全部通过；模拟浏览器 98 项通过。本轮最终代码的真实模型浏览器 98 项也全部通过。接口测试服务日志直接写文件，失败日志保存到 REDPEN_TEST_ARTIFACTS 指定位置，默认 /tmp/redpen-test-failures，避免无人读取的管道阻塞服务。

应用跨模型验收使用 tests/fixtures/editorial-drafts.json 的三篇合成稿，首篇另交第二版，全部保留实际生成与引擎检查结果：

```sh
python3 scripts/evaluate_models.py --model deepseek-v4.1-flash --out /tmp/redpen-flash-evidence
python3 scripts/evaluate_models.py --model deepseek-v4-pro --out /tmp/redpen-pro-evidence
```

这会真实调用模型并消耗额度。输出目录必须是新目录，不能覆盖旧失败记录。它验证应用模型通道与强制校验流程，不等同于模型自主阅读 SKILL.md 后执行工具的跨模型测试。

本轮 flash 四次分别产出 17、16、17、16 条批注；pro 前三次产出 8、15、9 条，最后一篇首次超时，单独复测后两轮校验通过，产出 19 条。成功产物均为 0 ERROR／0 WARN、锚定率 100%。保留首次超时，不能据此宣称所有请求首次成功。

打包命令：

```sh
python3 scripts/package_release.py --out /tmp/red-pen-release.tar.gz
```

白名单排除本地配置、密钥、稿件和开发证据；RELEASE.json 记录包内文件 SHA-256。应用的 /healthz 与 /api/bootstrap 返回运行代码 build 标识，可用于核对实际部署版本。
