"""私有化部署功能状态与无限额度单元测试。

不依赖 PG / TestClient,直接测 state 模块的纯函数与兼容结构。
"""
from __future__ import annotations

from app.infra.license.state import (
    ALL_FEATURES,
    EDITIONS,
    _PLAN_ALIAS,
    _resolve_edition,
)


def test_editions_have_all_three_tiers():
    assert set(EDITIONS) == {"community", "professional", "enterprise"}


def test_all_editions_enable_all_features():
    for edition in EDITIONS.values():
        assert edition["features"] == frozenset(ALL_FEATURES)


def test_professional_features_cover_all_8():
    assert EDITIONS["professional"]["features"] == frozenset(ALL_FEATURES)


def test_enterprise_features_cover_all_8():
    assert EDITIONS["enterprise"]["features"] == frozenset(ALL_FEATURES)


def test_all_editions_have_unlimited_quotas():
    for edition in EDITIONS.values():
        assert all(value == -1 for value in edition["quotas"].values())


def test_resolve_edition_direct_hit():
    assert _resolve_edition("community") == "community"
    assert _resolve_edition("professional") == "professional"
    assert _resolve_edition("enterprise") == "enterprise"


def test_resolve_edition_legacy_standard_alias():
    """老 lic 的 plan='standard' 必须映射到 professional,保护既有客户。"""
    assert _PLAN_ALIAS["standard"] == "professional"
    assert _resolve_edition("standard") == "professional"


def test_resolve_edition_unknown_falls_back_to_community():
    """未知 plan(防御性):回退 community,不抛错。"""
    assert _resolve_edition("nonexistent-plan") == "community"
    assert _resolve_edition("") == "community"


def test_edition_features_are_independent_of_payload():
    """旧授权文件的功能勾选不再裁剪私有化部署的功能。"""
    assert EDITIONS["community"]["features"] == frozenset(ALL_FEATURES)


def test_all_quota_keys_are_unlimited():
    for edition in EDITIONS.values():
        for key in ("max_resumes_per_month", "max_hr_users", "max_jobs"):
            assert edition["quotas"][key] == -1
