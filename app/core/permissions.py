"""
Central Permission Registry & Service Scope Constants for Syragent.

Single source of truth for:
  - ServiceScopeMode (ALL vs SELECTED services per user)
  - PermissionCode enum (24 granular `<module>:<action>` codes)
  - PERMISSION_CATALOG (structured Vietnamese metadata for Dashboard UI Matrix)
"""

import enum
from typing import TypedDict


class ServiceScopeMode(str, enum.Enum):
    """Determines whether a Sub-Admin accesses all company services or a selected subset."""

    ALL = "ALL"
    SELECTED = "SELECTED"


class PermissionCode(str, enum.Enum):
    """Granular permission codes granted directly by Super Admin to Sub-Admins."""

    # Company
    COMPANY_READ = "company:read"
    COMPANY_UPDATE = "company:update"

    # Services
    SERVICE_READ = "service:read"
    SERVICE_CREATE = "service:create"
    SERVICE_UPDATE = "service:update"
    SERVICE_DELETE = "service:delete"

    # Widget Customizer
    WIDGET_READ = "widget:read"
    WIDGET_UPDATE = "widget:update"

    # AI Agent
    AGENT_READ = "agent:read"
    AGENT_CONFIGURE = "agent:configure"
    AGENT_TEST = "agent:test"

    # Knowledge Base (RAG)
    KNOWLEDGE_READ = "knowledge:read"
    KNOWLEDGE_WRITE = "knowledge:write"
    KNOWLEDGE_DELETE = "knowledge:delete"

    # ReAct Agent Tools
    TOOL_READ = "tool:read"
    TOOL_MANAGE = "tool:manage"
    TOOL_TEST = "tool:test"

    # Conversations
    CONVERSATION_READ = "conversation:read"
    CONVERSATION_UPDATE = "conversation:update"
    CONVERSATION_DELETE = "conversation:delete"

    # Users & Access Management
    USER_READ = "user:read"
    USER_CREATE = "user:create"
    USER_UPDATE = "user:update"
    USER_DELETE = "user:delete"

    # Usage & Quota Analytics
    USAGE_READ = "usage:read"
    USAGE_MANAGE = "usage:manage"

    # Billing & Tier Subscriptions
    BILLING_READ = "billing:read"
    BILLING_MANAGE = "billing:manage"


ALL_PERMISSION_CODES: frozenset[str] = frozenset(p.value for p in PermissionCode)

# Any user having at least one of these permissions needs to list their accessible services
# (e.g., to populate service dropdowns in Conversations, Knowledge, Widget, Agent, Tools, Usage tabs).
SERVICE_ACCESS_PERMISSIONS: frozenset[str] = frozenset(
    {
        PermissionCode.SERVICE_READ.value,
        PermissionCode.SERVICE_CREATE.value,
        PermissionCode.SERVICE_UPDATE.value,
        PermissionCode.SERVICE_DELETE.value,
        PermissionCode.WIDGET_READ.value,
        PermissionCode.WIDGET_UPDATE.value,
        PermissionCode.AGENT_READ.value,
        PermissionCode.AGENT_CONFIGURE.value,
        PermissionCode.AGENT_TEST.value,
        PermissionCode.KNOWLEDGE_READ.value,
        PermissionCode.KNOWLEDGE_WRITE.value,
        PermissionCode.KNOWLEDGE_DELETE.value,
        PermissionCode.TOOL_READ.value,
        PermissionCode.TOOL_MANAGE.value,
        PermissionCode.TOOL_TEST.value,
        PermissionCode.CONVERSATION_READ.value,
        PermissionCode.CONVERSATION_UPDATE.value,
        PermissionCode.CONVERSATION_DELETE.value,
        PermissionCode.USAGE_READ.value,
        PermissionCode.USAGE_MANAGE.value,
    }
)


class PermissionCatalogItem(TypedDict):
    code: str
    module: str
    module_label: str
    label: str
    description: str


PERMISSION_CATALOG: list[PermissionCatalogItem] = [
    # 1. Company
    {
        "code": PermissionCode.COMPANY_READ.value,
        "module": "company",
        "module_label": "Doanh nghiệp",
        "label": "Xem thông tin công ty",
        "description": "Xem tên và thông tin cơ bản của doanh nghiệp",
    },
    {
        "code": PermissionCode.COMPANY_UPDATE.value,
        "module": "company",
        "module_label": "Doanh nghiệp",
        "label": "Cập nhật công ty",
        "description": "Đổi tên và chỉnh sửa thông tin doanh nghiệp",
    },
    # 2. Services
    {
        "code": PermissionCode.SERVICE_READ.value,
        "module": "service",
        "module_label": "Quản lý Dịch vụ",
        "label": "Xem dịch vụ & mã nhúng",
        "description": "Xem danh sách dịch vụ, thống kê và sao chép mã nhúng Widget",
    },
    {
        "code": PermissionCode.SERVICE_CREATE.value,
        "module": "service",
        "module_label": "Quản lý Dịch vụ",
        "label": "Tạo dịch vụ mới",
        "description": "Khởi tạo dịch vụ và mã slug mới cho doanh nghiệp",
    },
    {
        "code": PermissionCode.SERVICE_UPDATE.value,
        "module": "service",
        "module_label": "Quản lý Dịch vụ",
        "label": "Chỉnh sửa dịch vụ",
        "description": "Sửa tên dịch vụ, mã slug, URL whitelist và kích hoạt lại dịch vụ",
    },
    {
        "code": PermissionCode.SERVICE_DELETE.value,
        "module": "service",
        "module_label": "Quản lý Dịch vụ",
        "label": "Tạm dừng dịch vụ",
        "description": "Tạm dừng / vô hiệu hóa dịch vụ và ngừng phục vụ Chat Widget",
    },
    # 3. Widget
    {
        "code": PermissionCode.WIDGET_READ.value,
        "module": "widget",
        "module_label": "Giao diện Widget",
        "label": "Xem cấu hình Widget",
        "description": "Xem giao diện, màu sắc, lời chào và câu hỏi gợi ý của Widget",
    },
    {
        "code": PermissionCode.WIDGET_UPDATE.value,
        "module": "widget",
        "module_label": "Giao diện Widget",
        "label": "Tùy biến giao diện Widget",
        "description": "Chỉnh sửa màu thương hiệu, avatar, lời chào và starter prompts",
    },
    # 4. AI Agent
    {
        "code": PermissionCode.AGENT_READ.value,
        "module": "agent",
        "module_label": "Cấu hình Trợ lý AI",
        "label": "Xem cấu hình Trợ lý AI",
        "description": "Xem thông tin mô hình ngôn ngữ lớn (LLM) của dịch vụ",
    },
    {
        "code": PermissionCode.AGENT_CONFIGURE.value,
        "module": "agent",
        "module_label": "Cấu hình Trợ lý AI",
        "label": "Cấu hình mô hình AI",
        "description": "Khởi tạo và thay đổi nhà cung cấp / mô hình LLM cho Agent",
    },
    {
        "code": PermissionCode.AGENT_TEST.value,
        "module": "agent",
        "module_label": "Cấu hình Trợ lý AI",
        "label": "Chat kiểm thử (Playground)",
        "description": "Gửi câu hỏi kiểm thử phản hồi RAG & ReAct trực tiếp trong Playground",
    },
    # 5. Knowledge Base
    {
        "code": PermissionCode.KNOWLEDGE_READ.value,
        "module": "knowledge",
        "module_label": "Kho Tri thức & RAG",
        "label": "Xem kho tri thức",
        "description": "Xem danh sách tài liệu và các đoạn tri thức đã vector hóa",
    },
    {
        "code": PermissionCode.KNOWLEDGE_WRITE.value,
        "module": "knowledge",
        "module_label": "Kho Tri thức & RAG",
        "label": "Nạp tài liệu & văn bản",
        "description": "Upload file (.pdf, .docx, .xlsx, .txt, .html) và nạp văn bản vào kho RAG",
    },
    {
        "code": PermissionCode.KNOWLEDGE_DELETE.value,
        "module": "knowledge",
        "module_label": "Kho Tri thức & RAG",
        "label": "Xóa dữ liệu tri thức",
        "description": "Xóa từng đoạn tri thức hoặc xóa toàn bộ dữ liệu theo nguồn tài liệu",
    },
    # 6. Agent Tools (ReAct)
    {
        "code": PermissionCode.TOOL_READ.value,
        "module": "tool",
        "module_label": "Công cụ & Hành động (ReAct)",
        "label": "Xem danh sách công cụ",
        "description": "Xem thông tin các REST API Tools đã gắn cho AI Agent",
    },
    {
        "code": PermissionCode.TOOL_MANAGE.value,
        "module": "tool",
        "module_label": "Công cụ & Hành động (ReAct)",
        "label": "Quản lý công cụ & Auth Headers",
        "description": "Tạo, sửa, bật/tắt, xóa REST API Tool và cấu hình khóa xác thực",
    },
    {
        "code": PermissionCode.TOOL_TEST.value,
        "module": "tool",
        "module_label": "Công cụ & Hành động (ReAct)",
        "label": "Chạy kiểm thử công cụ",
        "description": "Thực thi gọi thử API Tool trực tiếp từ Dashboard",
    },
    # 7. Conversations
    {
        "code": PermissionCode.CONVERSATION_READ.value,
        "module": "conversation",
        "module_label": "Cuộc trò chuyện",
        "label": "Xem lịch sử hội thoại",
        "description": "Theo dõi danh sách hội thoại, nội dung tin nhắn và vết suy luận ReAct",
    },
    {
        "code": PermissionCode.CONVERSATION_UPDATE.value,
        "module": "conversation",
        "module_label": "Cuộc trò chuyện",
        "label": "Cập nhật trạng thái hội thoại",
        "description": "Đổi trạng thái (Đang chat / Cần hỗ trợ / Đã xong) và tiêu đề hội thoại",
    },
    {
        "code": PermissionCode.CONVERSATION_DELETE.value,
        "module": "conversation",
        "module_label": "Cuộc trò chuyện",
        "label": "Xóa cuộc trò chuyện",
        "description": "Xóa vĩnh viễn phiên hội thoại và toàn bộ tin nhắn bên trong",
    },
    # 8. Users
    {
        "code": PermissionCode.USER_READ.value,
        "module": "user",
        "module_label": "Phân quyền Nhân sự",
        "label": "Xem danh sách nhân sự",
        "description": "Xem danh sách tài khoản, quyền hạn và trạng thái nhân sự trong công ty",
    },
    {
        "code": PermissionCode.USER_CREATE.value,
        "module": "user",
        "module_label": "Phân quyền Nhân sự",
        "label": "Tạo tài khoản Sub-Admin",
        "description": "Tạo mới tài khoản nhân sự và cấp quyền trong phạm vi mình sở hữu",
    },
    {
        "code": PermissionCode.USER_UPDATE.value,
        "module": "user",
        "module_label": "Phân quyền Nhân sự",
        "label": "Cấp quyền, sửa & khóa nhân sự",
        "description": "Thay đổi quyền, phạm vi dịch vụ, đặt lại mật khẩu và khóa/mở khóa Sub-Admin",
    },
    {
        "code": PermissionCode.USER_DELETE.value,
        "module": "user",
        "module_label": "Phân quyền Nhân sự",
        "label": "Xóa tài khoản Sub-Admin",
        "description": "Xóa vĩnh viễn tài khoản Sub-Admin khỏi công ty",
    },
    # 9. Usage & Quota Analytics
    {
        "code": PermissionCode.USAGE_READ.value,
        "module": "usage",
        "module_label": "Thống kê & Hạn mức (Usage)",
        "label": "Xem thống kê Usage & Chi phí",
        "description": "Xem biểu đồ tiêu thụ token, chi phí ước tính, trạng thái hạn mức và nhật ký lượt gọi AI",
    },
    {
        "code": PermissionCode.USAGE_MANAGE.value,
        "module": "usage",
        "module_label": "Thống kê & Hạn mức (Usage)",
        "label": "Cấu hình hạn mức Quota",
        "description": "Chỉnh sửa hạn mức token/lượt gọi hàng tháng, ngưỡng cảnh báo và chế độ chặn vượt hạn mức",
    },
    # 10. Billing & Subscriptions
    {
        "code": PermissionCode.BILLING_READ.value,
        "module": "billing",
        "module_label": "Gói cước & Thanh toán",
        "label": "Xem gói cước & lịch sử giao dịch",
        "description": "Xem gói đăng ký hiện tại, bảng giá Tier và lịch sử hóa đơn thanh toán PayOS",
    },
    {
        "code": PermissionCode.BILLING_MANAGE.value,
        "module": "billing",
        "module_label": "Gói cước & Thanh toán",
        "label": "Nâng/hạ gói & thanh toán PayOS",
        "description": "Tạo đơn nâng cấp/gia hạn gói Tier qua VietQR PayOS, hủy đơn và hạ gói cước",
    },
]
