# 自定义控制台（gpustack-ui）构建与部署

GPUStack 仓库不包含前端源码：镜像构建时，`hack/install.sh` 会从 COS 下载上游
`gpustack-ui` 的预编译包到 `gpustack/ui/`，再由 `uv build` 打进 wheel。
本部署改用 fork `wong-hao/gpustack-ui` 构建出的 `dist/`（包含可用的组织管理页），
并通过 `docker-compose/docker-compose.override.yml` 里的 `UI_DOWNLOAD: "false"`
阻止构建时重新下载上游包。

`gpustack/ui/` 在 `.gitignore` 中，不随仓库走；镜像构建前必须先在构建机上准备好它，
否则镜像能构建成功，但服务启动时会报 `directory '.../gpustack/ui' does not exist`。

下面命令里的路径按当前部署约定：

- 主仓库检出：`/root/gpustack`
- 前端 fork 检出：`/root/gpustack-ui`

## 第一次部署

在部署服务器上（需要 Node 20+，`corepack` 自带）：

```bash
# 1. 拉取前端 fork 并安装依赖（只需一次）
git clone https://github.com/wong-hao/gpustack-ui.git /root/gpustack-ui
cd /root/gpustack-ui
corepack enable pnpm
pnpm install --frozen-lockfile --registry=https://registry.npmmirror.com

# 2. 构建前端
pnpm build

# 3. 把产物放进主仓库构建上下文的 gpustack/ui/
rm -rf /root/gpustack/gpustack/ui
mkdir -p /root/gpustack/gpustack/ui
cp -a /root/gpustack-ui/dist/. /root/gpustack/gpustack/ui/
```

确认主仓库的 `docker-compose/docker-compose.override.yml` 已包含
`UI_DOWNLOAD: "false"`（见该文件 `build.args`），然后重建镜像：

```bash
cd /root/gpustack/docker-compose
GIT_COMMIT=$(git -C /root/gpustack rev-parse HEAD) \
  docker compose -f docker-compose.server.yaml -f docker-compose.override.yml up --build -d
```

验证镜像里是自定义前端：

```bash
docker run --rm --entrypoint sh gpustack/gpustack:cdut -c \
  'u=$(python3 -c "import gpustack,os;print(os.path.dirname(gpustack.__file__))")/ui; grep -rl user-directory $u/js'
```

有输出说明组织管理页已进镜像；浏览器强制刷新后，管理员菜单「访问控制 → 组织」
应显示组织列表而不是「企业版功能」提示页。

## 每次更新前端

只改了 `wong-hao/gpustack-ui` 的源码并提交后：

```bash
cd /root/gpustack-ui
git pull
# 仅在 pnpm-lock.yaml 有变化时需要重新安装
pnpm install --frozen-lockfile --registry=https://registry.npmmirror.com
pnpm build

rm -rf /root/gpustack/gpustack/ui
mkdir -p /root/gpustack/gpustack/ui
cp -a /root/gpustack-ui/dist/. /root/gpustack/gpustack/ui/

cd /root/gpustack/docker-compose
GIT_COMMIT=$(git -C /root/gpustack rev-parse HEAD) \
  docker compose -f docker-compose.server.yaml -f docker-compose.override.yml up --build -d
```

如果只是想在当前容器里快速生效、不重建镜像（容器重建后失效）：

```bash
UIDIR=$(docker exec gpustack-server python3 -c \
  "import gpustack,os;print(os.path.join(os.path.dirname(gpustack.__file__),'ui'))")
docker cp /root/gpustack-ui/dist/. gpustack-server:$UIDIR/
```

`gpustack/ui` 按请求从磁盘读取，无需重启容器；强制刷新浏览器即可。`docker cp`
是合并复制，会保留镜像里 `static/charts`、`static/catalog_icons` 等附加文件。

## 不在服务器上装 Node：本地构建后上传

在 Windows/WSL 等本地环境构建同理（Windows 原生 `max build` 会因 umi 生成文件的
路径反斜杠报错，建议用 WSL；仓库的 `pnpm-lock.yaml` 已锁版本）：

```bash
# 本地（fork 检出根目录）
pnpm install --frozen-lockfile --registry=https://registry.npmmirror.com
pnpm build
tar -czf ui-dist.tgz -C dist .

# 上传后，在服务器上
rm -rf /root/gpustack/gpustack/ui && mkdir -p /root/gpustack/gpustack/ui
tar -xzf /tmp/ui-dist.tgz -C /root/gpustack/gpustack/ui
```

之后同样执行上面的重建镜像命令。

## 注意

- 每次换主仓库检出、重新 clone 或清理出 `gpustack/ui` 后，都要重新执行产物复制，
  再重建镜像。
- 由于关闭了 `UI_DOWNLOAD`，构建不会再自动拉取上游新前端。升级上游 UI 时，在
  fork 里 `git fetch upstream && git merge upstream/main`，处理冲突（重点是
  `src/pages/organizations/index.tsx`）后重新构建部署。
- 合并上游后若 `pnpm-lock.yaml` 变化，需要重新 `pnpm install`。
