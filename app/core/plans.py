"""
Subscription Tiers & Pricing Catalog (Single Source of Truth).

Defines all Syragent subscription tiers, VND monthly/yearly pricing (~20% yearly
discount), and monthly AI token / request quota limits synchronized automatically
into `company_quotas` upon verified payment or plan downgrade/expiration.
"""

import enum
from dataclasses import dataclass


class PlanCode(str, enum.Enum):
    STARTER = "STARTER"
    GROWTH = "GROWTH"
    PRO = "PRO"
    ENTERPRISE = "ENTERPRISE"


class BillingCycle(str, enum.Enum):
    MONTHLY = "MONTHLY"
    YEARLY = "YEARLY"


@dataclass(frozen=True)
class PlanDefinition:
    code: PlanCode
    name: str
    tagline: str
    badge: str | None
    rank: int
    price_monthly_vnd: int
    price_yearly_vnd: int
    yearly_discount_pct: int
    monthly_token_limit: int
    monthly_request_limit: int
    features: tuple[str, ...]
    is_popular: bool = False


PLANS_CATALOG: tuple[PlanDefinition, ...] = (
    PlanDefinition(
        code=PlanCode.STARTER,
        name="Starter",
        tagline="Khởi đầu miễn phí cho website nhỏ & thử nghiệm RAG",
        badge="Miễn phí mãi mãi",
        rank=0,
        price_monthly_vnd=0,
        price_yearly_vnd=0,
        yearly_discount_pct=0,
        monthly_token_limit=1_000_000,
        monthly_request_limit=5_000,
        features=(
            "1.000.000 token AI / tháng",
            "5.000 lượt gọi AI / tháng",
            "Đầy đủ 6 mô hình AI quản lý tập trung",
            "Kho Tri thức RAG + Chat Widget 1 dòng",
            "Xác thực người dùng Mức 2 & ReAct Tools",
        ),
        is_popular=False,
    ),
    PlanDefinition(
        code=PlanCode.GROWTH,
        name="Growth",
        tagline="Dành cho cửa hàng & doanh nghiệp đang tăng trưởng lưu lượng",
        badge="Phổ biến nhất",
        rank=1,
        price_monthly_vnd=299_000,
        price_yearly_vnd=2_870_000,
        yearly_discount_pct=20,
        monthly_token_limit=10_000_000,
        monthly_request_limit=50_000,
        features=(
            "10.000.000 token AI / tháng (gấp 10x Starter)",
            "50.000 lượt gọi AI / tháng",
            "Tự động mở hạn mức toàn bộ dịch vụ công ty",
            "Ưu tiên xử lý ReAct Action Gateway & RAG",
            "Xuất báo cáo Usage CSV & giám sát chi phí",
        ),
        is_popular=True,
    ),
    PlanDefinition(
        code=PlanCode.PRO,
        name="Pro",
        tagline="Tối ưu cho hệ thống thương mại điện tử & đa chi nhánh",
        badge="Doanh nghiệp",
        rank=2,
        price_monthly_vnd=799_000,
        price_yearly_vnd=7_670_000,
        yearly_discount_pct=20,
        monthly_token_limit=35_000_000,
        monthly_request_limit=200_000,
        features=(
            "35.000.000 token AI / tháng",
            "200.000 lượt gọi AI / tháng",
            "Phù hợp chạy GPT-4o, Claude 3.5 Sonnet, Gemini Pro",
            "Phân quyền RBAC 28 mã quyền theo dịch vụ",
            "Chế độ Strict Mode & kiểm soát trần từng dịch vụ",
        ),
        is_popular=False,
    ),
    PlanDefinition(
        code=PlanCode.ENTERPRISE,
        name="Enterprise",
        tagline="Quy mô lớn cho tập đoàn, chuỗi bán lẻ & hệ thống ERP/CRM",
        badge="Quy mô lớn",
        rank=3,
        price_monthly_vnd=1_999_000,
        price_yearly_vnd=19_190_000,
        yearly_discount_pct=20,
        monthly_token_limit=120_000_000,
        monthly_request_limit=1_000_000,
        features=(
            "120.000.000 token AI / tháng",
            "1.000.000 lượt gọi AI / tháng",
            "Tối ưu lưu lượng đồng thời cho nhiều website",
            "Zero-Trust HMAC Tools cho ERP/CRM nội bộ",
            "Hỗ trợ kỹ thuật ưu tiên & đối soát hóa đơn",
        ),
        is_popular=False,
    ),
)

PLANS_BY_CODE: dict[str, PlanDefinition] = {p.code.value: p for p in PLANS_CATALOG}


def normalize_plan_code(raw: str | PlanCode | None) -> PlanCode:
    val = raw.value if isinstance(raw, PlanCode) else str(raw or "").strip().upper()
    if val in PLANS_BY_CODE:
        return PlanCode(val)
    return PlanCode.STARTER


def get_plan(code: str | PlanCode) -> PlanDefinition:
    key = code.value if isinstance(code, PlanCode) else str(code or "").strip().upper()
    if key not in PLANS_BY_CODE:
        raise ValueError(f"Gói dịch vụ '{code}' không tồn tại.")
    return PLANS_BY_CODE[key]


def get_cycle_days(cycle: str | BillingCycle) -> int:
    c = cycle.value if isinstance(cycle, BillingCycle) else str(cycle or "").strip().upper()
    return 365 if c == BillingCycle.YEARLY.value else 30


def compute_plan_price_vnd(
    plan_code: str | PlanCode,
    billing_cycle: str | BillingCycle,
    *,
    demo_amount_override: int = 0,
) -> int:
    """Compute exact server-side VND price. Never trust client-supplied amounts."""
    plan = get_plan(plan_code)
    c = billing_cycle.value if isinstance(billing_cycle, BillingCycle) else str(billing_cycle or "").strip().upper()
    base_price = plan.price_yearly_vnd if c == BillingCycle.YEARLY.value else plan.price_monthly_vnd
    if base_price <= 0:
        return 0
    if demo_amount_override and demo_amount_override >= 2000:
        return int(demo_amount_override)
    return int(base_price)
