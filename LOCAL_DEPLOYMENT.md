# NautilusTrader 本地环境部署

本指南面向当前仓库的源码开发。以 macOS ARM64 和 Ubuntu 为主路径，从工具链检查到 Python 扩展导入和合成数据回测。命令默认在仓库根目录执行，使用 Bash 或 Zsh。[上游安装指南](docs/getting_started/installation.md) · [开发环境指南](docs/developer_guide/environment_setup.md)

## 0. 部署前处理外部依赖

先以「源码构建 + 合成回测」验收环境。这一路径使用本地模拟交易所和进程内数据。Docker、数据库、行情文件、交易所账号和 API 密钥仅在下表指定的分支中需要。

| 外部依赖                                    | 什么时候需要                      | 部署前的处理                                                                                                                                               |
| --------------------------------------- | --------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------- |
| Git、GNU Make、Bash、curl、jq、原生编译工具        | 从源码构建                       | 安装第 1 节的平台工具。确认 `origin/develop` 可解析、仓库可写，构建磁盘有足够空间容纳 `target/`、`python/.venv` 与缓存。                                                                  |
| Rust、uv、CPython                         | 从源码构建 Python 扩展             | Rust 读 `rust-toolchain.toml`，uv 用 `make install-uv` 安装仓库锁定版本，Python 由 `UV_PYTHON` 选取。版本范围读 `python/pyproject.toml`。                                  |
| 下载源和出站网络                                | 首次安装工具、补齐依赖缓存、检查新的 Cargo 依赖 | 确认 Git 远端、Rust 工具链分发、Astral 安装器及 uv 的 CPython 下载源、PyPI 索引与 wheel 下载、Cargo 索引及 crate 下载可用。受限网络先配好组织镜像或代理及 CA。Cargo 冷却期检查在缺少受信记录时也会访问 `crates.io` API。 |
| Docker Compose、Redis、PostgreSQL、pgAdmin | 缓存后端、Redis 消息流或相关集成测试       | 按需启动。Compose 使用本机回环端口 Redis `6379`、PostgreSQL `5432`、pgAdmin 默认 `5051`。先排除端口冲突。需要 PostgreSQL 时再初始化本地 schema。                                         |
| 历史数据、对象存储、持久化路径                         | 真实历史回测、目录、审计或大数据集测试         | 本地 Parquet Catalog 与本地 Event Store 准备合适目录及权限。远程 Catalog 按后端准备访问权限。仓库大测试数据和有授权限制的供应商数据走各自的获取路径。                                                       |
| 场所 HTTP/WS、供应商权限、API 凭据                 | 实时行情、Sandbox、Testnet 或外部执行  | 选定 adapter 和环境后，再确认 DNS/TLS、HTTP/WS、品种覆盖和权限。私有接口按对应集成文档准备专用凭据，通过本机环境或密钥管理注入。                                                                         |

执行以下检查。Git 引用、版本或平台工具有缺项时，先补齐再构建。首次安装 Rust、Python、uv 和依赖需要网络，或有匹配平台与版本的预置缓存。[版本配置](rust-toolchain.toml) · [Python 配置](python/pyproject.toml) · [工具锁定](.nautilus-engineering/tools.toml) · [Cargo 冷却期](docs/developer_guide/environment_setup.md#rust-dependency-cooldown)

```bash
git status --short --branch
git rev-parse --verify origin/develop
df -h .
command -v git make bash curl jq clang
printf 'Rust: %s\n' "$(bash scripts/rust-toolchain.sh)"
printf 'uv: %s\n' "$(bash scripts/uv-version.sh)"
```

如果 `origin/develop` 缺失，且 `origin` 对应的仓库有 `develop` 分支，取回该引用后重查。

```bash
git fetch origin refs/heads/develop:refs/remotes/origin/develop
git rev-parse --verify origin/develop
```

若旧项目环境残留 `UV_PROJECT_ENVIRONMENT` 或 `PYO3_PYTHON` 指向其他 checkout，清理当前 shell 和启动文件里的旧值。以下路径使用本仓库的 `python/.venv`。项目的 `Cargo.lock` 和 `python/uv.lock` 保持原有锁定解析。[环境变量说明](docs/developer_guide/environment_setup.md#4-configure-environment-variables)

## 1. 安装平台工具及仓库锁定版本

### macOS ARM64

安装 Xcode Command Line Tools。安装完检查 Clang 和 SDK 路径。若缺 `jq`，可通过已配置的包管理器安装，例如 Homebrew。确认终端与工具是同一 CPU 架构。仓库支持的平台版本见安装指南。[平台支持](docs/getting_started/installation.md)

```bash
xcode-select --install
xcode-select -p
clang --version
# 仅当缺少 jq 且已安装 Homebrew
brew install jq
```

### Ubuntu

安装本机编译、链接及检查依赖。Cargo 在 Linux 链接配置中使用 lld，`patchelf` 用于 Python 扩展的 Linux 打包和链接路径处理。[Cargo 平台配置](.cargo/config.toml) · [Python 构建说明](python/README.md)

```bash
sudo apt-get update
sudo apt-get install -y build-essential clang lld curl git make pkg-config jq patchelf
ldd --version
```

### Windows x86_64

如需原生构建，按安装指南配置 VS 2022 C++ Build Tools、Clang 和 GNU Make。PowerShell 使用自己的环境变量语法。若采用 WSL，在 WSL 内完成 Ubuntu 路径，保持解释器及构建产物在同一环境。[Windows 源码安装](docs/getting_started/installation.md#from-source)

### 安装或选择 Rust 和 uv

按源码安装指南安装 rustup，重新打开终端或加载其环境。uv 使用仓库的单独目标安装。执行后确认 `PATH` 解析到新版本。若仍指向旧 uv，检查安装器给出的目录顺序或重开终端。[Rustup 安装](docs/getting_started/installation.md#1-install-rustup) · [安装目标](Makefile)

首次安装 rustup 时，从官方安装器启动，再加载 Cargo 环境。

```bash
curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh
source "$HOME/.cargo/env"
```

随后在仓库根目录安装锁定工具链。

```bash
rustup toolchain install "$(bash scripts/rust-toolchain.sh)"
rustc --version
cargo --version

make install-uv
hash -r
command -v uv
uv --version
```

## 2. 建立 Python 环境并构建

示例选择 CPython 3.13。已安装多个解释器时，可将 `UV_PYTHON` 指定为兼容解释器的绝对路径。`make sync` 按锁文件安装开发、测试和可视化依赖。`make build-debug` 调用 maturin，把当前 checkout 的 PyO3 扩展装进项目环境。[Python 构建清单](python/pyproject.toml) · [Makefile](Makefile)

```bash
export UV_PYTHON=3.13
make sync

export PYO3_PYTHON="$PWD/python/.venv/bin/python"
export PYTHONHOME="$("$PYO3_PYTHON" -c 'import sys; print(sys.base_prefix)')"

if [ "$(uname -s)" = "Linux" ]; then
  PYTHON_LIB_DIR="$("$PYO3_PYTHON" -c 'import sysconfig; print(sysconfig.get_config_var("LIBDIR"))')"
  export LD_LIBRARY_PATH="$PYTHON_LIB_DIR${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
fi

make build-debug
```

独立终端运行 PyO3 相关 Rust 测试时，按上面的命令重新设置解释器和库路径。直接调用 uv 时，从 `python/` 运行或使用 `--project python`。日常改动后重跑 `make build-debug`，修改公开绑定和相关 Rust 文档时再按生成流程执行 `make py-stubs`。[生成产物说明](docs/developer_guide/rust.md#generated-python-artifacts)

## 3. 验收导入和本地回测

先确认 import 版本与 `python/pyproject.toml` 一致，`sys.executable` 指向项目环境，包路径属于当前 checkout。

```bash
uv run --project python --no-sync python -c '
import sys
import nautilus_trader
from nautilus_trader.backtest import BacktestEngine

print(sys.executable)
print(nautilus_trader.__version__, nautilus_trader.__file__)
print(BacktestEngine)
'
```

运行官方 quickstart。脚本生成固定随机种子的 10,000 根 EUR/USD Bar，在 `SIM` 场所完成回测和报表计算。通过标准是进程退出码为零。再运行仓库内的模拟成交用例，核对订单已提交且成交、Cache 中可查到订单和持仓。[合成回测脚本](docs/getting_started/quickstart.py) · [模拟成交断言](python/tests/unit/backtest/test_backtest_engine_default_ids.py)

```bash
uv run --project python --no-sync python docs/getting_started/quickstart.py

uv run --project python --no-sync pytest -q \
  python/tests/unit/backtest/test_backtest_engine_default_ids.py::test_overridden_strategy_trades_under_a_class_derived_id
```

## 4. 按任务接入可选依赖

### 数据库和消息总线

只测试 Redis 时，启动 Redis 并确认返回 `PONG`。

```bash
docker compose -f .docker/docker-compose.yml up -d redis
docker compose -f .docker/docker-compose.yml exec -T redis redis-cli ping
```

需要 PostgreSQL 时，启动容器，待 `pg_isready` 显示 `accepting connections` 后执行 `make init-db`。该目标面向仓库 Compose 默认用户名和数据库 `nautilus`。已有实例或自定义角色使用同 checkout 的 CLI 和 schema 指南。旧 PostgreSQL 卷先按上游说明备份和迁移。[Compose 配置](.docker/docker-compose.yml) · [数据库初始化和 CLI](docs/developer_guide/environment_setup.md#services)

```bash
docker compose -f .docker/docker-compose.yml up -d postgres
docker compose -f .docker/docker-compose.yml exec -T postgres pg_isready -U nautilus -d nautilus
make init-db
docker compose -f .docker/docker-compose.yml exec -T postgres \
  psql -U nautilus -d nautilus -Atc "SELECT to_regclass('public.order_event');"
```

查询应返回 `order_event`。

要跑同时依赖 Redis 和 PostgreSQL 的 Python 用例，可用 `make init-services` 拉起整套服务并初始化 schema。验收时设置 `NAUTILUS_TEST_INFRASTRUCTURE=1`，避免端口不可达时用例自动跳过。Compose 默认凭据只用于本机开发，`make stop-services` 关闭容器并保留 PostgreSQL 命名卷。[服务测试说明](.docker/README.md) · [Python 集成用例](python/tests/integration/test_live_node_cache.py)

```bash
make init-services
NAUTILUS_TEST_INFRASTRUCTURE=1 uv run --project python --no-sync pytest -q \
  python/tests/integration/test_live_node_cache.py
make stop-services
```

### 历史数据和测试数据

- 有自备历史数据时，按 Catalog 文档设置本地路径、品种、数据类型和时间区间。教程有各自的数据目录，按对应说明设置 `NAUTILUS_DATA_DIR`。云对象存储另需该后端的网络和授权。[数据目录](docs/concepts/data/catalog.md) · [教程数据准备](docs/developer_guide/test_datasets.md#tutorial-test-data)
- 测试需要仓库大 fixtures 时，先执行下方准备命令。它从项目测试数据站下载缺失文件并核对 SHA-256。`TEST_DATA_ROOT_PATH` 可指向共享的本地缓存。供应商受限数据按测试数据文档自行获取。[测试数据说明](docs/developer_guide/test_datasets.md#dataset-categories)

```bash
make check-cargo-cooldown
cargo run --locked -p nautilus-testkit --bin prepare-test-data
```

### 实时行情和沙盒

初次验证实时链路，使用只注册行情客户端的 Lighter Testnet 示例。预期日志出现连接、订阅和行情事件，按 Ctrl+C 停止。Sandbox 示例使用 Binance 公开现货行情和本地模拟执行，仍需场所 HTTP/WS 出站。接入私有场所接口前按 adapter 文档确认账户、API 权限和 Testnet 配置。[Lighter 行情示例](examples/live/lighter/data_tester.py) · [Sandbox 示例](examples/live/sandbox/exec_tester.py) · [适配器文档](docs/integrations)

```bash
uv run --project python --no-sync python examples/live/lighter/data_tester.py
```

## 5. 常见阻塞和开发门禁

| 现象                                       | 处理                                                                       |
| ---------------------------------------- | ------------------------------------------------------------------------ |
| `uv` 版本不在清单范围                            | 执行 `make install-uv`，重新检查 `command -v uv` 与 `uv --version`。              |
| Rust 工具链不可用、Clang 或 lld 找不到              | 确认 rustup 安装版本及 `PATH`，再按平台配置检查 Clang、SDK 和 linker。                      |
| Cargo 冷却期报 Git 基线、网络或校验错误                | 检查 `origin/develop` 和网络、CA、镜像配置。使用同一 checkout 的锁文件与供给链数据后重试。             |
| 找不到 `_libnautilus`，或 Python import 到 1.x | 检查 `sys.executable` 与包路径，清理旧环境覆盖，回到项目环境重新构建。                             |
| Linux 提示缺少 `libpython`                   | 核对 `PYO3_PYTHON`、`PYTHONHOME` 和 `LD_LIBRARY_PATH` 是否来自同一解释器。             |
| 链接阶段内存或磁盘不足                              | 检查可用空间，适当降低 `CARGO_BUILD_JOBS`。如需将构建产物放到另一块盘，参照 Makefile 的 `TARGET_DIR`。 |
| Compose 端口被占用或数据库尚未就绪                    | 确认可用本机端口和容器状态，用 `redis-cli ping` / `pg_isready` 验证后再跑集成用例。               |

完整贡献工作流再安装仓库锁定的开发工具与 Git hooks。按改动范围选 Rust 或 Python 测试，提交前走项目门禁。[开发工具安装](docs/developer_guide/environment_setup.md#2-install-development-tools) · [贡献指南](CONTRIBUTING.md) · [项目架构与开发导航](PROJECT_ARCHITECTURE_ANALYSIS.md)

```bash
cargo install cargo-binstall --version "$(bash scripts/cargo-tool-version.sh cargo-binstall)" --locked
make install-tools
prek install
```
