# -*- coding: utf-8 -*-
"""
数据层基础设施：MySQL 连接池、事务包装、表结构 DDL 与初始化。

初始化拆分为两步，由调用方显式组合：
    init_schema()    建表 + 结构/数据迁移（幂等）
    seed_defaults()  灌默认配置（风格角色 / sys_config 开关，幂等）
本模块导入期不建表、不连库（连接池仍为懒加载）。

连接配置从环境变量读取（.env 或系统环境变量）：
    DB_HOST / DB_PORT / DB_USER / DB_PASSWORD / DB_NAME（默认 mozao）
"""
from __future__ import annotations

import os
import re
from pathlib import Path

import pymysql
from pymysql.cursors import DictCursor
from dbutils.pooled_db import PooledDB

from ..logger import get_logger
from ..secret_encrypt import encrypt_secret

logger = get_logger("db")

# ---------- .env 加载（兼容 python -m uvicorn 直启，不依赖 run_web.py） ----------
from dotenv import load_dotenv as _load_dotenv

_load_dotenv(Path(__file__).resolve().parent.parent.parent / ".env", override=False)

# ---------- MySQL 连接配置（均来自环境变量，不硬编码） ----------
DB_HOST = os.environ.get("DB_HOST", "127.0.0.1")
DB_PORT = int(os.environ.get("DB_PORT", "3306") or 3306)
DB_USER = os.environ.get("DB_USER", "root")
DB_PASSWORD = os.environ.get("DB_PASSWORD", "")
DB_NAME = os.environ.get("DB_NAME", "mozao")

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

__all__ = [
    "DB_HOST", "DB_PORT", "DB_USER", "DB_PASSWORD", "DB_NAME",
    "_TxConn", "_connect", "_column_names", "_get_pool", "_valid_email",
    "auto_init_enabled", "init_schema", "seed_defaults", "init_db",
]


def _valid_email(email: str) -> bool:
    return bool(EMAIL_RE.match(email))


class _TxConn:
    """pymysql 连接的事务包装：`with conn:` 块内执行 SQL，
    正常退出 commit，异常 rollback，最后关闭连接（语义对齐旧 sqlite3 的 with 块）。"""

    def __init__(self, conn: pymysql.connections.Connection):
        self._conn = conn

    def __enter__(self) -> "_TxConn":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            if exc_type is None:
                self._conn.commit()
            else:
                self._conn.rollback()
        finally:
            try:
                self._conn.close()
            except Exception:
                pass

    def execute(self, sql: str, params=None):
        cur = self._conn.cursor()
        cur.execute(sql, params)
        return cur

    def rollback(self) -> None:
        """显式中途回滚（唯一键冲突等需"回滚后读已有行"的场景）。"""
        self._conn.rollback()

    def executescript(self, script: str):
        """逐条执行多条 SQL（MySQL 驱动不支持多语句一次执行）。"""
        cur = self._conn.cursor()
        for stmt in script.split(";"):
            stmt = stmt.strip()
            if stmt:
                cur.execute(stmt)
        return cur


# ---------- MySQL 连接池（多线程并发安全） ----------
_pool = None


def _get_pool():
    global _pool
    if _pool is None:
        _pool = PooledDB(
            creator=pymysql,
            maxconnections=20,
            mincached=2,
            maxcached=5,
            blocking=True,
            host=DB_HOST,
            port=DB_PORT,
            user=DB_USER,
            password=DB_PASSWORD,
            database=DB_NAME,
            charset="utf8mb4",
            cursorclass=DictCursor,
            autocommit=False,
            connect_timeout=5,
        )
    return _pool


def _connect() -> _TxConn:
    conn = _get_pool().connection()
    return _TxConn(conn)


def _column_names(conn: _TxConn, table: str) -> set[str]:
    rows = conn.execute(f"SHOW COLUMNS FROM `{table}`").fetchall()
    return {r["Field"] for r in rows}


_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INT AUTO_INCREMENT PRIMARY KEY,
    username VARCHAR(50) NOT NULL,
    pass_hash VARCHAR(200) NOT NULL,
    balance DOUBLE NOT NULL DEFAULT 0,
    is_admin INT NOT NULL DEFAULT 0,
    created_at DOUBLE NOT NULL,
    email VARCHAR(120),
    is_agent INT NOT NULL DEFAULT 0,
    agent_discount DOUBLE NOT NULL DEFAULT 1.0,
    invite_code VARCHAR(50),
    referrer_id INT,
    UNIQUE KEY uk_users_username (username),
    UNIQUE KEY uk_users_email (email),
    UNIQUE KEY uk_users_invite (invite_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""
_SESSIONS = """
CREATE TABLE IF NOT EXISTS sessions (
    token VARCHAR(100) PRIMARY KEY,
    user_id INT NOT NULL,
    created_at DOUBLE NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""
_PROJECT_OWNER = """
CREATE TABLE IF NOT EXISTS project_owner (
    project_id VARCHAR(200) PRIMARY KEY,
    user_id INT NOT NULL,
    price DOUBLE NOT NULL DEFAULT 0,
    discount DOUBLE NOT NULL DEFAULT 1.0,
    created_at DOUBLE NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""
_RECHARGES = """
CREATE TABLE IF NOT EXISTS recharges (
    id INT AUTO_INCREMENT PRIMARY KEY,
    user_id INT NOT NULL,
    amount DOUBLE NOT NULL,
    note TEXT,
    created_at DOUBLE NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""
_COMMISSION = """
CREATE TABLE IF NOT EXISTS commission_log (
    id INT AUTO_INCREMENT PRIMARY KEY,
    agent_id INT NOT NULL,
    buyer_id INT NOT NULL,
    amount DOUBLE NOT NULL,
    kind VARCHAR(20) NOT NULL,
    project_id VARCHAR(200) DEFAULT '',
    note TEXT,
    created_at DOUBLE NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""
_REFUNDS = """
CREATE TABLE IF NOT EXISTS refund_requests (
    id INT AUTO_INCREMENT PRIMARY KEY,
    user_id INT NOT NULL,
    amount DOUBLE NOT NULL,
    reason TEXT,
    status VARCHAR(20) NOT NULL DEFAULT 'pending',
    admin_note TEXT,
    created_at DOUBLE NOT NULL,
    handled_at DOUBLE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""
# ---- 小墨AI 对话（REQ-小墨AI 一期）：会话 + 消息（唯一新增持久化）----
_CONVERSATIONS = """
CREATE TABLE IF NOT EXISTS conversations (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    project_id VARCHAR(200) NOT NULL,
    user_id INT NOT NULL,
    title VARCHAR(200) NOT NULL DEFAULT '',
    mode VARCHAR(32) NOT NULL DEFAULT 'chapter_eval',
    created_at DOUBLE NOT NULL,
    updated_at DOUBLE NOT NULL,
    KEY idx_conv_project (project_id),
    KEY idx_conv_user (user_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""
_MESSAGES = """
CREATE TABLE IF NOT EXISTS messages (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    conversation_id BIGINT NOT NULL,
    role VARCHAR(16) NOT NULL,
    content MEDIUMTEXT NOT NULL,
    extra JSON NULL,
    created_at DOUBLE NOT NULL,
    KEY idx_msg_conv (conversation_id, id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""
# ---- 小墨AI 独立计费账本（TECH-小墨AI计费 v0.2，D4=B：不进项目 settle.json）----
# status：settled=已结算 / pending=待补扣（D3=3B 结算失败留痕）
_ASSISTANT_BILLING = """
CREATE TABLE IF NOT EXISTS assistant_billing (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    user_id INT NOT NULL,
    project_id VARCHAR(200) NOT NULL,
    conversation_id BIGINT NOT NULL,
    request_id VARCHAR(64) NOT NULL,
    user_message_id BIGINT NULL,
    assistant_message_id BIGINT NULL,
    mode VARCHAR(16) NOT NULL DEFAULT 'platform',
    status VARCHAR(16) NOT NULL DEFAULT 'settled',
    chars INT NOT NULL DEFAULT 0,
    unit_price DOUBLE NOT NULL DEFAULT 3.0,
    due DOUBLE NOT NULL DEFAULT 0,
    charged DOUBLE NOT NULL DEFAULT 0,
    owe DOUBLE NOT NULL DEFAULT 0,
    commission_granted INT NOT NULL DEFAULT 0,
    created_at DOUBLE NOT NULL,
    updated_at DOUBLE NOT NULL,
    UNIQUE KEY uk_ab_project_request (project_id, request_id),
    KEY idx_ab_user_time (user_id, created_at),
    KEY idx_ab_conv (conversation_id),
    KEY idx_ab_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""


_SKILLS = """CREATE TABLE IF NOT EXISTS writing_skills (
    id INT AUTO_INCREMENT PRIMARY KEY,
    name VARCHAR(80) NOT NULL,
    description VARCHAR(255) DEFAULT '',
    prompt_append TEXT,
    role VARCHAR(20) NOT NULL DEFAULT '',
    applicable_stages VARCHAR(200) NOT NULL DEFAULT '',
    version VARCHAR(20) NOT NULL DEFAULT '1',
    is_active INT NOT NULL DEFAULT 1,
    sort_order INT NOT NULL DEFAULT 0,
    created_at DOUBLE NOT NULL,
    KEY idx_ws_role (role)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

_SKILL_MARKET = """CREATE TABLE IF NOT EXISTS skill_market (
    id INT AUTO_INCREMENT PRIMARY KEY,
    author_id INT NOT NULL,
    name VARCHAR(80) NOT NULL,
    description VARCHAR(255) DEFAULT '',
    prompt_append TEXT,
    role VARCHAR(20) NOT NULL DEFAULT '',
    applicable_stages VARCHAR(200) NOT NULL DEFAULT '',
    downloads INT NOT NULL DEFAULT 0,
    created_at DOUBLE NOT NULL,
    KEY idx_sm_author (author_id),
    KEY idx_sm_role (role)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

_STYLE_ROLES = """CREATE TABLE IF NOT EXISTS style_roles (
    id INT AUTO_INCREMENT PRIMARY KEY,
    user_id INT NOT NULL DEFAULT 0,
    name VARCHAR(80) NOT NULL,
    description VARCHAR(255) DEFAULT '',
    role_prompt TEXT,
    reference_text TEXT,
    is_active INT NOT NULL DEFAULT 1,
    sort_order INT NOT NULL DEFAULT 0,
    created_at DOUBLE NOT NULL,
    KEY idx_sr_user (user_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

_STYLE_ROLE_SKILLS = """CREATE TABLE IF NOT EXISTS style_role_skills (
    id INT AUTO_INCREMENT PRIMARY KEY,
    role_id INT NOT NULL,
    skill_type VARCHAR(8) NOT NULL DEFAULT 'admin',
    skill_id INT NOT NULL,
    sort_order INT NOT NULL DEFAULT 0,
    created_at DOUBLE NOT NULL,
    UNIQUE KEY uk_srs_role_skill (role_id, skill_type, skill_id),
    KEY idx_srs_role (role_id),
    KEY idx_srs_skill (skill_type, skill_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

_USER_SKILLS = """CREATE TABLE IF NOT EXISTS user_skills (
    id INT AUTO_INCREMENT PRIMARY KEY,
    user_id INT NOT NULL,
    name VARCHAR(80) NOT NULL,
    description VARCHAR(255) DEFAULT '',
    prompt_append TEXT,
    role VARCHAR(20) NOT NULL DEFAULT '',
    applicable_stages VARCHAR(200) NOT NULL DEFAULT '',
    is_active INT NOT NULL DEFAULT 1,
    created_at DOUBLE NOT NULL,
    market_id INT NOT NULL DEFAULT 0,
    KEY idx_us_user (user_id),
    KEY idx_us_market (market_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

_TEARDOWN = """CREATE TABLE IF NOT EXISTS book_teardown (
    id INT AUTO_INCREMENT PRIMARY KEY,
    genre VARCHAR(50) NOT NULL DEFAULT '',
    title VARCHAR(120) NOT NULL,
    summary VARCHAR(1000) DEFAULT '',
    content TEXT,
    source_project VARCHAR(64) DEFAULT '',
    source_type VARCHAR(10) NOT NULL DEFAULT 'research',
    view_count INT NOT NULL DEFAULT 0,
    status INT NOT NULL DEFAULT 1,
    created_at DOUBLE NOT NULL,
    updated_at DOUBLE NOT NULL,
    KEY idx_td_genre (genre),
    KEY idx_td_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

# 统一技能表（REQ-技能统一 阶段二）：把 writing_skills/user_skills/skill_market 收敛为单表。
# source ∈ {platform, user, market} 区分权限与信任级别：
#   platform：owner_id=0，管理员可信（拼 system 前不强制清洗）；
#   user/market：owner_id=用户，用户可写（拼 system 前统一清洗）。
# 旧 4 表保留不 DROP（迁移回退与存量核对用），运行时读写全部走本表。
_SKILLS_UNIFIED = """CREATE TABLE IF NOT EXISTS skills (
    id INT AUTO_INCREMENT PRIMARY KEY,
    source VARCHAR(16) NOT NULL,
    owner_id INT NOT NULL DEFAULT 0,
    name VARCHAR(80) NOT NULL,
    description VARCHAR(255) DEFAULT '',
    prompt_append TEXT,
    role VARCHAR(20) NOT NULL DEFAULT '',
    applicable_stages VARCHAR(200) NOT NULL DEFAULT '',
    version VARCHAR(20) NOT NULL DEFAULT '1',
    is_active INT NOT NULL DEFAULT 1,
    sort_order INT NOT NULL DEFAULT 0,
    downloads INT NOT NULL DEFAULT 0,
    market_id INT NOT NULL DEFAULT 0,
    created_at DOUBLE NOT NULL,
    KEY idx_sk_owner (source, owner_id),
    KEY idx_sk_role (role),
    KEY idx_sk_market (market_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

# Agent 全链路中间状态（模块1）：单次用户请求（trace_id）下所有 Agent 动作明细。
# 覆盖每轮 LLM 调用的 Prompt/原始返回/Token 消耗/耗时/错误栈，支撑问题回溯、
# 阶段2 监控仪表盘（成功率/单步耗时按 scene 聚合）、用户维度行为与质量分析。
_AGENT_TRACE = """CREATE TABLE IF NOT EXISTS agent_trace (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    trace_id VARCHAR(64) NOT NULL,
    project_id VARCHAR(200) NOT NULL DEFAULT '',
    user_id INT NOT NULL DEFAULT 0,
    scene VARCHAR(50) NOT NULL DEFAULT '',
    step_type VARCHAR(30) NOT NULL DEFAULT '',
    step_order INT NOT NULL DEFAULT 0,
    step_name VARCHAR(200) DEFAULT '',
    system_prompt MEDIUMTEXT,
    user_input MEDIUMTEXT,
    raw_output MEDIUMTEXT,
    token_in INT NOT NULL DEFAULT 0,
    token_out INT NOT NULL DEFAULT 0,
    token_total INT NOT NULL DEFAULT 0,
    duration_ms INT NOT NULL DEFAULT 0,
    success INT NOT NULL DEFAULT 1,
    error_info TEXT,
    model VARCHAR(100) DEFAULT '',
    extra JSON,
    created_at DOUBLE NOT NULL,
    KEY idx_at_trace (trace_id, step_order),
    KEY idx_at_project (project_id, id),
    KEY idx_at_user (user_id, id),
    KEY idx_at_scene (scene, id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

# 后台开关管理（REQ-后台开关管理）：全局开关唯一权威源。
# 以表中数据为准：新增开关由 seed_feature_flags 幂等自动入表（默认值），
# 项目 config.json 快照不迁移、不改写（覆盖仅在 webapp 内存态生效）。
_SYS_CONFIG = """CREATE TABLE IF NOT EXISTS sys_config (
    id INT AUTO_INCREMENT PRIMARY KEY,
    config_key VARCHAR(128) NOT NULL,
    config_value VARCHAR(1024) NOT NULL DEFAULT '',
    config_group VARCHAR(64) NOT NULL,
    config_type VARCHAR(16) NOT NULL,
    label VARCHAR(128) NOT NULL,
    description VARCHAR(1024),
    is_system TINYINT NOT NULL DEFAULT 0,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    updated_by VARCHAR(64),
    UNIQUE KEY uk_config_key (config_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""
_SYS_CONFIG_LOG = """CREATE TABLE IF NOT EXISTS sys_config_log (
    id INT AUTO_INCREMENT PRIMARY KEY,
    config_key VARCHAR(128) NOT NULL,
    old_value VARCHAR(1024),
    new_value VARCHAR(1024),
    operator VARCHAR(64) NOT NULL,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    KEY idx_log_key (config_key),
    KEY idx_log_time (created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

# ---- R34 批次 0：R35/R41/R42 三张新表预置（字段按各 TECH 的 DDL 章节）----
# R35 选题草案：选题发生在建书前、无项目目录可落，故入库；id 以 tp_ 前缀。
_TOPIC_PROPOSALS = """CREATE TABLE IF NOT EXISTS topic_proposals (
    id VARCHAR(32) PRIMARY KEY,
    user_id INT NOT NULL,
    seed_text TEXT,
    genre VARCHAR(64) NOT NULL DEFAULT '',
    audience VARCHAR(64) NOT NULL DEFAULT '',
    cards JSON NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'draft',
    project_id VARCHAR(200) NOT NULL DEFAULT '',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    KEY idx_tp_user (user_id),
    KEY idx_tp_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""
# R41 资产包元信息：id 以 ap_ 前缀；资产文件落数据根 assets/{user_id}/{ap_id}/。
_ASSET_PACKS = """CREATE TABLE IF NOT EXISTS asset_packs (
    id VARCHAR(32) PRIMARY KEY,
    user_id INT NOT NULL,
    name VARCHAR(128) NOT NULL,
    asset_type VARCHAR(32) NOT NULL DEFAULT '',
    source_project_id VARCHAR(200) NOT NULL DEFAULT '',
    source_range VARCHAR(64) NOT NULL DEFAULT '',
    payload_path VARCHAR(512) NOT NULL DEFAULT '',
    schema_version INT NOT NULL DEFAULT 1,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    KEY idx_ap_user (user_id),
    KEY idx_ap_type (user_id, asset_type)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""
# R42 用户自定义导出预设：TECH-R42 只明确 rules_json 内容，其余列为预设 CRUD 所需最小字段。
_EXPORT_PRESETS = """CREATE TABLE IF NOT EXISTS export_presets (
    id VARCHAR(32) PRIMARY KEY,
    user_id INT NOT NULL,
    project_id VARCHAR(200) NOT NULL DEFAULT '',
    name VARCHAR(80) NOT NULL,
    rules_json JSON NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    KEY idx_ep_user (user_id),
    KEY idx_ep_project (project_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""


def auto_init_enabled() -> bool:
    """是否允许进程启动时自动建表/灌默认配置（导入模块永远不触发）。

    优先级：MOZAO_AUTO_INIT 显式设置 > MOZAO_ENV 推断。
    - MOZAO_AUTO_INIT=1/true/yes/on → 开；=0/false/no/off → 关；
    - 未显式设置时：MOZAO_ENV=production/prod → 关（生产不隐式建表），
      其余（开发/测试）→ 开。
    """
    raw = (os.environ.get("MOZAO_AUTO_INIT") or "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    env = (os.environ.get("MOZAO_ENV") or "").strip().lower()
    return env not in ("production", "prod")


def init_schema() -> None:
    """建表 + 结构/数据迁移（幂等，IF NOT EXISTS / 缺列才补）。

    只负责 schema 与历史数据迁移，不灌业务默认配置；默认配置交给 seed_defaults。
    """
    # 延迟导入：避免 base <-> 业务子模块的循环依赖
    from .teardowns import _ensure_teardown_user_id
    from .topics import _ensure_topic_project_id
    from .users import _make_invite_code

    with _connect() as conn:
        _run_schema_ddl(conn)
        _ensure_teardown_user_id()
        _ensure_topic_project_id()
        cols = _column_names(conn, "users")
        _migrate_user_columns(conn, cols)
        _migrate_skill_columns(conn)
        _backfill_invite_codes(conn, _make_invite_code)
        _migrate_byok_keys(conn, cols)


def seed_defaults() -> None:
    """灌默认配置（风格角色 + sys_config 开关），幂等；单个失败仅告警不阻断启动。"""
    from .style_roles import _seed_style_roles
    from .config import seed_feature_flags

    _seed_guarded(_seed_style_roles, "风格角色")
    _seed_guarded(seed_feature_flags, "sys_config 开关")


def init_db() -> None:
    """兼容入口：建表 + 灌默认配置。

    新代码请按需分别调用 init_schema() / seed_defaults()（谁启动谁负责）。
    """
    init_schema()
    seed_defaults()


def _run_schema_ddl(conn) -> None:
    """init_schema 拆：执行全量建表 DDL（幂等，IF NOT EXISTS）。"""
    for ddl in (_SCHEMA, _SESSIONS, _PROJECT_OWNER, _RECHARGES, _COMMISSION, _REFUNDS, _SKILLS, _USER_SKILLS, _SKILL_MARKET,
                _STYLE_ROLES, _STYLE_ROLE_SKILLS, _TEARDOWN, _AGENT_TRACE, _SKILLS_UNIFIED,
                _SYS_CONFIG, _SYS_CONFIG_LOG, _CONVERSATIONS, _MESSAGES,
                _ASSISTANT_BILLING,
                # R34 批次 0 预置：三张新表（只加常量不加入本元组不会建表）
                _TOPIC_PROPOSALS, _ASSET_PACKS, _EXPORT_PRESETS):
        conn.execute(ddl)


def _migrate_user_columns(conn, cols) -> None:
    """init_schema 拆：老 users 表缺列时补列（幂等保护）。"""
    if "email" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN email VARCHAR(120)")
        conn.execute("ALTER TABLE users ADD UNIQUE KEY uk_users_email (email)")
    if "is_agent" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN is_agent INT NOT NULL DEFAULT 0")
    if "agent_discount" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN agent_discount DOUBLE NOT NULL DEFAULT 1.0")
    if "invite_code" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN invite_code VARCHAR(50)")
        conn.execute("ALTER TABLE users ADD UNIQUE KEY uk_users_invite (invite_code)")
    if "referrer_id" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN referrer_id INT")
    # 用户自配模型（填了即用自己的 key，平台不扣费）
    if "llm_provider" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN llm_provider VARCHAR(30) NOT NULL DEFAULT ''")
    if "llm_api_key" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN llm_api_key VARCHAR(200) NOT NULL DEFAULT ''")
    if "llm_base_url" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN llm_base_url VARCHAR(200) NOT NULL DEFAULT ''")
    if "llm_model" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN llm_model VARCHAR(100) NOT NULL DEFAULT ''")
    if "llm_thinking" not in cols:
        # BYOK 思考开关（auto/on/off）：Ark 等思考型模型关掉思考才不会被推理吃满预算
        conn.execute("ALTER TABLE users ADD COLUMN llm_thinking VARCHAR(10) NOT NULL DEFAULT 'auto'")


def _migrate_skill_columns(conn) -> None:
    """init_schema 拆：user_skills/project_owner/writing_skills/skill_market/style_roles/style_role_skills 缺列补列。"""
    usk_cols = _column_names(conn, "user_skills")
    if "market_id" not in usk_cols:
        conn.execute("ALTER TABLE user_skills ADD COLUMN market_id INT NOT NULL DEFAULT 0")
        conn.execute("ALTER TABLE user_skills ADD KEY idx_us_market (market_id)")
    pcols = _column_names(conn, "project_owner")
    if "price" not in pcols:
        conn.execute("ALTER TABLE project_owner ADD COLUMN price DOUBLE NOT NULL DEFAULT 0")
    if "discount" not in pcols:
        conn.execute("ALTER TABLE project_owner ADD COLUMN discount DOUBLE NOT NULL DEFAULT 1.0")
    # writing_skills 加 role 字段：空=全局，researcher/architect/writer/reviewer=专属某角色
    scol = _column_names(conn, "writing_skills")
    if "role" not in scol:
        conn.execute("ALTER TABLE writing_skills ADD COLUMN role VARCHAR(20) NOT NULL DEFAULT ''")
        conn.execute("ALTER TABLE writing_skills ADD KEY idx_ws_role (role)")
    # REQ-技能统一：平台技能加适用阶段/版本元数据（空阶段=全阶段生效）
    if "applicable_stages" not in scol:
        conn.execute("ALTER TABLE writing_skills ADD COLUMN applicable_stages VARCHAR(200) NOT NULL DEFAULT ''")
    if "version" not in scol:
        conn.execute("ALTER TABLE writing_skills ADD COLUMN version VARCHAR(20) NOT NULL DEFAULT '1'")
    # user_skills 加适用阶段元数据（空阶段=全阶段生效）
    if "applicable_stages" not in _column_names(conn, "user_skills"):
        conn.execute("ALTER TABLE user_skills ADD COLUMN applicable_stages VARCHAR(200) NOT NULL DEFAULT ''")
    # skill_market 加适用阶段元数据（市场技能安装进 user_skills 时保留阶段）
    if "applicable_stages" not in _column_names(conn, "skill_market"):
        conn.execute("ALTER TABLE skill_market ADD COLUMN applicable_stages VARCHAR(200) NOT NULL DEFAULT ''")
    # style_roles 加 user_id 归属：0=平台内置，>0=用户自建
    sr_cols = _column_names(conn, "style_roles")
    if "user_id" not in sr_cols:
        conn.execute("ALTER TABLE style_roles ADD COLUMN user_id INT NOT NULL DEFAULT 0")
        conn.execute("ALTER TABLE style_roles ADD KEY idx_sr_user (user_id)")
    # style_roles 加 reference_text（P2-1 few-shot 风格范文，可空；存量数据兼容）
    if "reference_text" not in _column_names(conn, "style_roles"):
        conn.execute("ALTER TABLE style_roles ADD COLUMN reference_text TEXT")
    # style_role_skills 加 skill_type：admin=writing_skills / user=user_skills
    srs_cols = _column_names(conn, "style_role_skills")
    if "skill_type" not in srs_cols:
        conn.execute("ALTER TABLE style_role_skills ADD COLUMN skill_type VARCHAR(8) NOT NULL DEFAULT 'admin'")
        try:
            conn.execute("ALTER TABLE style_role_skills DROP INDEX uk_srs_role_skill")
        except Exception:
            pass
        conn.execute("ALTER TABLE style_role_skills ADD UNIQUE KEY uk_srs_role_skill (role_id, skill_type, skill_id)")


def _backfill_invite_codes(conn, make_invite_code) -> None:
    """init_schema 拆：老用户补邀请码（无码则按 id 生成 INV+id）。"""
    rows = conn.execute(
        "SELECT id FROM users WHERE invite_code IS NULL OR invite_code=''").fetchall()
    for r in rows:
        code = make_invite_code(r["id"])
        conn.execute("UPDATE users SET invite_code=%s WHERE id=%s", (code, r["id"]))


def _migrate_byok_keys(conn, cols) -> None:
    """init_schema 拆：存量明文 BYOK Key 迁移为密文（enc:v1: 前缀幂等；密钥缺失时跳过并警告）。"""
    if "llm_api_key" in cols:
        plain_rows = conn.execute(
            "SELECT id, llm_api_key FROM users "
            "WHERE llm_api_key IS NOT NULL AND llm_api_key<>'' "
            "AND llm_api_key NOT LIKE 'enc:v1:%'").fetchall()
        for r in plain_rows:
            enc = encrypt_secret(r["llm_api_key"])
            if enc:
                conn.execute("UPDATE users SET llm_api_key=%s WHERE id=%s", (enc, r["id"]))
            else:
                logger.warning("BYOK Key 加密迁移跳过: user_id=%d", r["id"])


def _seed_guarded(seed_fn, label) -> None:
    """seed_defaults 拆：种子化（幂等，失败仅告警不阻断启动）。"""
    try:
        seed_fn()
    except Exception as e:
        logger.warning("%s种子化跳过（不影响启动）: %s", label, e)
