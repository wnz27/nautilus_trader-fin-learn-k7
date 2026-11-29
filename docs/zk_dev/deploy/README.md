# ZK 本地研究环境部署

一键构建当前 checkout 的 NautilusTrader 镜像，启动 PostgreSQL 和 Redis，初始化数据库，再运行合成报价回测。该环境用于离线研究和开发验收。

## 前置条件

- 启动 Docker Desktop，使用本机 Docker context。确保 Docker Desktop 可访问且可写入
  `/Users/f27/local_data/zk_n_data`，并使用实体目录作为各个挂载点。
- 宿主需要 Bash、Git、curl、jq 和 OpenSSL。Rust、uv 和 Python 来自锁定基础镜像。
- 首次构建需访问镜像仓库、Debian 软件源、crates.io 和 Python 包索引。编译依赖经 HTTPS 下载，Docker 保留下载缓存。冷构建会编译 Rust release 镜像，检查 Docker 的内存、交换空间和可用磁盘。 [构建入口](Dockerfile) · [构建说明](../../developer_guide/environment_setup.md#builds)
- 本地镜像保留 release 优化，关闭全程序 LTO 以降低链接峰值内存。Docker 保存编译缓存，重试可复用已编译的依赖。
- PostgreSQL 和 Redis 的本机端口分别为 `127.0.0.1:15432` 和 `127.0.0.1:16379`。

## 启动与验收

从仓库根目录运行。脚本也可从其他目录用绝对路径执行。

```bash
./docs/zk_dev/deploy/deploy.bash
```

成功时 PostgreSQL 和 Redis 均显示 `healthy`。`runs/smoke.json` 记录最近一次成功验收，包含
`"status": "passed"` 和 `"quotes_replayed": 2`。当次是否成功以脚本退出码为准。验收使用 `SIM` 模拟场所。

首次启动生成 PostgreSQL 密码，文件放在数据根目录的 `config/postgres-password`。用户名和数据库名均为 `nautilus`。Compose 用文件 secret 传递密码。备份 PostgreSQL 时保留对应密码文件。初始化在一个事务中应用仓库 schema，重跑会检查已初始化的库。已有库的 schema 升级沿用仓库迁移流程。 [SQL 初始化与迁移](../../developer_guide/environment_setup.md#database-commands)

脚本复用已下载的服务镜像。新镜像逐个拉取，每张最多尝试三次，容器使用锁定摘要。

## 数据挂载

宿主根目录为 `/Users/f27/local_data/zk_n_data`。

| 子目录          | 容器路径                                     | 内容                                  |
| ------------ | ---------------------------------------- | ----------------------------------- |
| `postgres/`  | `/var/lib/postgresql`                    | PostgreSQL 18 数据目录。                 |
| `redis/`     | `/data`（Redis）                           | Redis AOF 持久化文件。                    |
| `catalog/`   | `/data/catalog`（NautilusTrader）          | Parquet 行情目录，`NAUTILUS_PATH=/data`。 |
| `runs/`      | `/data/runs`（NautilusTrader）             | 回测结果和 `smoke.json`。                 |
| `workspace/` | `/workspace`（NautilusTrader）             | 本地研究脚本。                             |
| `config/`    | 密码文件挂载到 `/run/secrets/postgres-password` | 本地密码与依赖检查缓存。                        |

下次运行会复用数据目录与数据库密码。停止服务时，Compose 移除容器，绑定目录中的文件继续保留。

```bash
./docs/zk_dev/deploy/deploy.bash check
./docs/zk_dev/deploy/deploy.bash status
./docs/zk_dev/deploy/deploy.bash down
```

`check` 解析 Compose 配置。 `status` 查看容器。 `down` 停止服务。

## 运行研究脚本

将脚本放进宿主的 `workspace/`。使用容器内的 `/data/catalog` 读取行情，将结果写到 `/data/runs`。

```bash
docker compose -f docs/zk_dev/deploy/compose.yaml run --rm --no-deps nautilus python /workspace/research.py
```

宿主程序连接数据库时使用上面的回环地址和端口。Compose 网络内使用 `postgres:5432` 和 `redis:6379`。应用里需显式配置数据库或消息总线后端。
