# 极空间 ZOS Docker Compose 完整部署教程

本教程使用公开镜像 `s1mpleboy/lumina-live-nas:latest`。不需要在极空间本地编译，也不需要配置 VPS、域名或公网端口。

> **低版本 ZOS（如部分 Z4 机型）请务必按下面两点操作**，否则可能一直显示“创建中”且项目删除不了：
>
> 1. 先在「Docker → 镜像 → 仓库」搜索并下载 `s1mpleboy/lumina-live-nas`（`latest` 标签），下载完成后再创建 Compose 项目；
> 2. 使用下文第三节的 **兼容版 Compose**（即仓库中的 [`compose.zspace.yaml`](../compose.zspace.yaml)），不要使用带资源限制的 `compose.yaml`。
>
> 已经卡住的处理方法见文末「一直显示“创建中”，项目删除不了」。

## 一、准备目录和文件

1. 打开极空间「文件管理」。
2. 在用于 Docker 数据的共享文件夹中新建 `lumina-live`。
3. 在 `lumina-live` 中新建 `config` 和 `data`。
4. 下载项目中的 `compose.zspace.yaml`（极空间兼容版，推荐），也可以直接复制第三节的内容。
5. 在「Docker → 镜像 → 仓库」先下载镜像 `s1mpleboy/lumina-live-nas:latest`，等待下载完成。

最终目录：

```text
lumina-live/
├── compose.zspace.yaml
├── config/
└── data/
```

兼容版不需要 `.env`，端口、目录等参数直接写在文件里。新版 ZOS 想用 `.env` 调参的，也可以改用 `compose.yaml` + `.env`。

## 二、在极空间创建 Compose 项目

不同 ZOS 版本的按钮文字可能略有差异，基本步骤如下：

1. 打开极空间「Docker」。
2. 进入「Compose」或「项目」。
3. 点击「新建项目」。
4. 项目名称填写 `lumina-live`。
5. “存储位置/项目目录”选择刚创建的 `lumina-live` 文件夹。
6. 选择“本地导入”上传 `compose.zspace.yaml`，或将第三节内容粘贴到编辑器。
7. 确认镜像为 `s1mpleboy/lumina-live-nas:latest`，且已在镜像页下载完成。
8. 点击「创建」「部署」或「启动」。

镜像已提前下载时，容器一般几秒内就会创建完成，约 30 秒后健康状态变为 `healthy`。之后后台开始首次检测频道，一般 1～5 分钟后订阅地址可用。

## 三、极空间可直接粘贴的 Compose（兼容版）

如果不想上传文件，可在 Compose 编辑器粘贴以下内容（与仓库中的 `compose.zspace.yaml` 相同）：

```yaml
version: "3.3"

services:
  lumina-live:
    image: s1mpleboy/lumina-live-nas:latest
    container_name: lumina-live
    restart: unless-stopped
    ports:
      - "18780:8780"
    environment:
      TZ: Asia/Shanghai
      REFRESH_INTERVAL: "1800"
      HTTP_TIMEOUT: "10"
      # 低性能机型可改为 "8"。
      CHANNEL_WORKERS: "12"
      MAX_CANDIDATES_PER_CHANNEL: "8"
      ALLOW_PRIVATE_UPSTREAMS: "false"
      LOG_LEVEL: INFO
    volumes:
      # 若提示相对路径无效，把左侧换成极空间「查询路径」返回的完整路径。
      - ./config:/config
      - ./data:/data
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "3"
```

这份兼容版去掉了 CPU/内存/进程数限制、只读根文件系统和权限裁剪等选项。这些选项在低版本 ZOS 的旧 Docker 上可能导致容器创建失败或界面卡住；对家庭局域网使用没有实际影响。

## 四、处理极空间目录路径

新版 ZOS 的 Compose 项目设置了“存储位置”后，一般可以直接使用：

```yaml
- ./config:/config
- ./data:/data
```

如果系统提示相对路径无效：

1. 在 Compose 或卷映射页面点击「查询路径」「选择文件夹」。
2. 分别选择 `config`、`data`。
3. 复制极空间返回的完整路径。
4. 把 Compose 中左侧路径替换为真实路径：

```yaml
volumes:
  - /极空间返回的完整路径/lumina-live/config:/config
  - /极空间返回的完整路径/lumina-live/data:/data
```

不要复制其他用户教程里的存储池编号。

## 五、确认容器状态

在「Docker → 容器 → lumina-live」中检查：

- 容器状态为“运行中”。
- 启动约 30 秒后健康状态为 `healthy`（只表示 Web 服务正常，不代表频道已检测完）。
- 首次频道检测需要 1～5 分钟，期间访问 `/healthz` 返回 503 属正常现象。
- 日志没有持续重复退出；若出现 `/config 不可写`、`/data 不可写`，按第十一节处理权限。

浏览器访问：

```text
http://极空间局域网IP:18780/
http://极空间局域网IP:18780/healthz
http://极空间局域网IP:18780/status.json
```

例如极空间 IP 为 `192.168.1.20`：

```text
http://192.168.1.20:18780/
```

## 六、在 APTV 添加订阅

在 APTV 中新增远程 M3U，地址填写：

```text
http://极空间局域网IP:18780/live/yangshi.m3u
```

示例：

```text
http://192.168.1.20:18780/live/yangshi.m3u
```

这个地址已经把央视、卫视和匹配成功的自定义频道合并在一个列表里。

建议在路由器中给极空间设置固定局域网 IP，否则 IP 变化后播放器地址也要修改。

## 七、维护自定义 M3U

浏览器打开 Web 管理后台：

```text
http://极空间局域网IP:18780/
```

切换到“M3U 管理”，可以：

1. 添加或删除远程 M3U 地址。
2. 添加频道名称、分组和播放地址。
3. 直接编辑原始 `local.m3u`。
4. 点击“保存并重新检测”。

文件会持久化在极空间的：

```text
lumina-live/config/local.m3u
```

如果自定义源是局域网 IPTV 地址，在 Compose 环境变量中改为：

```yaml
ALLOW_PRIVATE_UPSTREAMS: "true"
```

只对可信的本地源开启。

## 八、修改端口或性能参数

### 端口被占用

将端口映射改为：

```yaml
ports:
  - "18781:8780"
```

之后访问和 APTV 订阅都使用 `18781`。

### 低性能机型

把 `environment` 中的检测并发调低：

```yaml
environment:
  CHANNEL_WORKERS: "8"
```

兼容版默认不设置 CPU/内存限制。新版 ZOS 使用 `compose.yaml` 时，可在 `.env` 中设置 `MEM_LIMIT=512m`、`CPU_LIMIT=1.0`。

## 九、更新版本

在极空间 Compose 项目中：

1. 先在「镜像」页把 `s1mpleboy/lumina-live-nas:latest` 更新到最新（低版本 ZOS 建议这样做，避免在项目里拉镜像卡住）。
2. 停止项目或选择重新部署；如界面提供“重新拉取镜像”也可勾选。
3. 重新创建容器。
4. 保留原项目目录和卷映射。

如果使用 SSH：

```bash
cd /项目实际路径/lumina-live
docker compose -f compose.zspace.yaml pull
docker compose -f compose.zspace.yaml up -d --remove-orphans
```

更新镜像不会删除 `config` 和 `data`。

## 十、备份和迁移

备份整个 `lumina-live` 文件夹即可，重点包括：

```text
compose.zspace.yaml   # 或 compose.yaml + .env
config/
data/
```

换新极空间或其他 NAS 时：

1. 停止旧 Compose 项目。
2. 复制整个文件夹到新 NAS。
3. 修改绝对路径（若使用）。
4. 重新导入 Compose 并部署。

## 十一、极空间常见问题

### 一直显示“创建中”，项目删除不了

原因通常是：镜像还没下载完（创建项目时界面同时在拉镜像）、旧版 Docker 不支持 `compose.yaml` 里的资源限制选项，或者上一次卡住的容器还占着 `lumina-live` 这个名字。

处理步骤：

1. 在 Docker 应用的设置中关闭再开启 Docker（不同 ZOS 版本位置不同；找不到时重启极空间），然后删除卡住的项目和名为 `lumina-live` 的容器。
   能用 SSH 的话也可以执行 `docker rm -f lumina-live`。
2. 在「镜像 → 仓库」先下载 `s1mpleboy/lumina-live-nas:latest`，确认下载完成。
3. 用第三节的兼容版 Compose 重新创建项目。

新版镜像已精简到原来约四分之一大小，并修复了停止容器要等 30 秒的问题，正常情况下停止、删除都能在几秒内完成。若此前拉取过旧镜像，请先在镜像页更新到最新版。

### 日志提示 `/config 不可写` 或 `/data 不可写`

容器不会因此反复重启，而是每隔 10～60 秒自动重试。到「文件管理」中给 `lumina-live/config`、`lumina-live/data` 授予读写权限，稍等片刻即可自动恢复，无需重建容器。

### 镜像下载失败

- 确认镜像名称为 `s1mpleboy/lumina-live-nas:latest`。
- 检查极空间 DNS、网关和系统时间。
- 尝试在镜像仓库页面单独拉取该镜像。

### 容器一直 `unhealthy`

- 健康检查只确认 Web 服务存活，启动 30 秒后仍不健康说明服务没有起来。
- 查看容器日志：多数是 `config`、`data` 没有写权限，或端口 `18780` 被占用。

### Web 页面能开但频道很少

项目只发布本轮真实视频分片验证成功的频道。进入健康度面板查看离线频道，并通过“M3U 管理”添加自己合法可用的备用源。

### APTV 仍显示旧列表

在 APTV 中手动刷新或删除后重新添加订阅。也可以临时使用：

```text
http://极空间局域网IP:18780/live/yangshi.m3u?v=20260901
```

### 删除项目后配置不见了

如果删除 Compose 项目时同时选择删除宿主机目录，数据无法由容器恢复。更新、重建容器时不要勾选删除 `config`、`data`。
