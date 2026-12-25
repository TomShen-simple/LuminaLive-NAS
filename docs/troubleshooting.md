# 故障排查

## 查看状态

```bash
docker compose ps
docker compose logs --tail=300 lumina-live
curl -i http://NAS-IP:18780/healthz
curl -i http://NAS-IP:18780/status.json
```

## 图形界面一直“创建中”，项目删除不了

常见于极空间低版本 ZOS 等旧版 Docker 环境，通常由以下原因叠加造成：

1. **镜像还没下载完**：创建项目时界面会同时拉取镜像，网络慢时看起来像卡死。先在 NAS 的「镜像 / 仓库」页面单独下载 `s1mpleboy/lumina-live-nas:latest`，完成后再创建项目。
2. **旧 Docker 不支持部分 Compose 配置**：`cpus`、`mem_limit`、`pids_limit`、`read_only`、`cap_drop` 等在旧内核或旧 Docker 上可能导致创建失败。改用 [`compose.zspace.yaml`](../compose.zspace.yaml) 兼容版。
3. **之前卡住的容器还在**：再次创建会报 `container name "/lumina-live" is already in use`。

已经卡住时的处理：

- 在 NAS 的 Docker 应用设置里关闭再开启 Docker 服务（不同系统版本位置不同；找不到时重启 NAS），再删除项目；
- 或通过 SSH 执行：

```bash
docker rm -f lumina-live
```

当前版本镜像已经精简（下载量约为旧版的四分之一），并修复了停止容器需要等待 30 秒的问题，正常情况下停止/删除会在数秒内完成。

## 日志提示“不可写”

日志出现 `错误：/config 不可写` 或 `/data 不可写` 时，容器不会反复重启，而是每隔 10～60 秒自动重试。为映射的文件夹授予读写权限后无需重建容器，稍等即可自动恢复。

## 首次启动 503

首次启动需要下载源清单并读取真实视频分片。低性能 NAS 或网络较慢时可能需要 1～5 分钟。只要日志仍在运行且没有循环崩溃，继续等待即可。

## 频道断流后多久恢复

每个频道会保留最多 2 个备用地址（`BACKUP_SOURCES`）。快速巡检每 5 分钟（`WATCHDOG_INTERVAL`）检查一次正在使用的地址，失效就自动换成备用地址并更新订阅；所有地址都失效时，会提前触发一次全量检测（两次全量检测至少间隔 10 分钟）。

订阅更新后，播放器需要重新加载订阅才会用上新地址。APTV 等播放器一般在重新打开或手动刷新订阅时生效。Web 管理后台的频道列表会显示“备用 N”和最近一次自动切换的时间。

想更快发现断流，可以把 `WATCHDOG_INTERVAL` 调小（最小 60 秒），代价是巡检流量增加；设为 `0` 可关闭巡检。

## 远程 M3U 显示“下载失败，使用缓存”

原地址和备用地址都下载失败时，会自动使用最近一次成功下载的副本（默认最长 7 天，`SOURCE_CACHE_DAYS`），频道检测照常进行。如果长期显示“下载失败”，可以在“M3U 管理”中换成你能稳定访问的地址。

## 健康度只有个位数

健康度 = 通过验证的频道数 ÷ 配置的频道总数。突然只剩百分之几，通常不是频道都坏了，而是远程 M3U 列表没有下载下来。

1. 打开控制台首页。列表下载失败时，页面顶部会列出失败的地址和原因，状态显示为“来源异常”。
2. 查看日志中的 `playlist download failed`：

   ```bash
   docker compose logs --tail=300 lumina-live | grep playlist
   ```

3. 国内网络经常无法直连 `raw.githubusercontent.com`。公开的 GitHub 列表下载失败时，程序会依次尝试 jsDelivr 的 `gcore`、`testingcf` 节点、GitHub 原地址和 `fastly` 节点，旧的 `channels.json` 不用修改也能生效。带查询参数的地址可能含有私有令牌，不会转发给镜像。
4. 全部地址都失败时，会使用最近一次成功下载的副本（默认最长 7 天，`SOURCE_CACHE_DAYS`）。首次部署还没有副本，请检查 NAS 的 DNS 和外网连接，或在“M3U 管理”中换成 NAS 能访问的列表。

列表都正常但健康度仍偏低时，多半是带宽不足导致测速不达标，可以调低并发和门槛：

```dotenv
CHANNEL_WORKERS=12
MIN_STREAM_MBPS=1.0
```

## 频道少或缺少某个卫视

项目只发布本轮真实分片验证通过的频道。上游失效、地区限制或运营商路由都会导致频道临时缺席。可以在 `config/local.m3u` 添加自己的合法备用源，并在 `channels.json` 增加别名。

## 播放器仍显示旧频道

强制刷新订阅，或临时追加缓存参数：

```text
http://NAS-IP:18780/live/yangshi.m3u?v=2
```

服务端已经发送 `no-cache`，但部分播放器仍会自行缓存。

## 端口冲突

修改 `.env`：

```dotenv
HOST_PORT=18781
```

重新部署后订阅地址也要换成 `18781`。

## 数据目录没有权限

为运行 Docker 的系统服务授予 `config`、`data` 的读写权限。避免直接开放整个存储池权限。

容器的健康状态（`healthy`）只表示 Web 服务在运行；首次扫描期间 `/healthz` 返回 503 属于正常现象。

## 内存或 CPU 占用高

扫描阶段会短时升高。弱性能设备可以设置：

```dotenv
CHANNEL_WORKERS=6
MEM_LIMIT=512m
CPU_LIMIT=1.0
```

## 本地 IPTV 被过滤

私网源默认禁用以防止远程清单借容器访问 NAS 内网。只有在你明确使用可信 `local.m3u` 时设置：

```dotenv
ALLOW_PRIVATE_UPSTREAMS=true
```

