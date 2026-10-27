import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { Bell, Contact, KeyRound, LogOut } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Modal } from "@/components/ui/modal";
import { ApiError, fetchJSON } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { formatRoleLabel } from "@/lib/roles";

/**
 * 顶栏:页标题 + 通知 + 用户菜单。
 *
 * 搜索已下放到各个有列表的模块自身 (人才库 / 岗位 / 面试 / 题集),
 * 顶栏不再承担搜索入口,避免"看着是全局搜索、行为只搜人才库"的预期错位。
 *
 * - 通知:占位下拉,真实通知后端待 M6 实装,这里先反馈"暂无新通知"避免控件像坏的
 * - 用户菜单:展示邮箱 + 角色 + 登出。Sidebar 底部用同一交互逻辑
 */
export function Topbar({ title }: { title: string }) {
  const { user, logout } = useAuth();
  const navigate = useNavigate();
  const [openMenu, setOpenMenu] = useState<"none" | "bell" | "user">("none");
  const [changePasswordOpen, setChangePasswordOpen] = useState(false);
  const [currentPassword, setCurrentPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [passwordError, setPasswordError] = useState<string | null>(null);
  const [passwordSubmitting, setPasswordSubmitting] = useState(false);
  const [contactOpen, setContactOpen] = useState(false);
  const [contactName, setContactName] = useState("");
  const [contactPhone, setContactPhone] = useState("");
  const [contactError, setContactError] = useState<string | null>(null);
  const [contactLoading, setContactLoading] = useState(false);
  const [contactSubmitting, setContactSubmitting] = useState(false);

  const initials = user?.email.slice(0, 2).toUpperCase() ?? "—";

  function openChangePassword() {
    setOpenMenu("none");
    setPasswordError(null);
    setCurrentPassword("");
    setNewPassword("");
    setConfirmPassword("");
    setChangePasswordOpen(true);
  }

  async function openRecruitmentContact() {
    setOpenMenu("none");
    setContactOpen(true);
    setContactError(null);
    setContactLoading(true);
    try {
      const contact = await fetchJSON<{
        contact_name: string | null;
        contact_phone: string | null;
      }>("/api/users/me/contact");
      setContactName(contact.contact_name ?? "");
      setContactPhone(contact.contact_phone ?? "");
    } catch (error) {
      setContactError(error instanceof ApiError ? error.message : "联系人信息加载失败");
    } finally {
      setContactLoading(false);
    }
  }

  async function submitRecruitmentContact() {
    setContactError(null);
    setContactSubmitting(true);
    try {
      const contact = await fetchJSON<{
        contact_name: string | null;
        contact_phone: string | null;
      }>("/api/users/me/contact", {
        method: "PUT",
        body: JSON.stringify({
          contact_name: contactName,
          contact_phone: contactPhone,
        }),
      });
      setContactName(contact.contact_name ?? "");
      setContactPhone(contact.contact_phone ?? "");
      setContactOpen(false);
    } catch (error) {
      setContactError(error instanceof ApiError ? error.message : "联系人信息保存失败");
    } finally {
      setContactSubmitting(false);
    }
  }

  async function submitChangePassword() {
    setPasswordError(null);
    if (newPassword !== confirmPassword) {
      setPasswordError("两次输入的新密码不一致");
      return;
    }
    if (newPassword.length < 8) {
      setPasswordError("新密码至少需要 8 位");
      return;
    }
    setPasswordSubmitting(true);
    try {
      await fetchJSON<{ message: string }>("/api/auth/change-password", {
        method: "POST",
        body: JSON.stringify({
          current_password: currentPassword,
          new_password: newPassword,
          confirm_password: confirmPassword,
        }),
      });
      setChangePasswordOpen(false);
      logout();
      navigate("/login", { replace: true });
    } catch (error) {
      setPasswordError(error instanceof ApiError ? error.message : "密码修改失败");
    } finally {
      setPasswordSubmitting(false);
    }
  }

  return (
    <header className="h-16 bg-white border-b border-[var(--color-border-subtle)] flex items-center justify-between px-6 gap-4 shrink-0 relative">
      <h1 className="font-heading font-semibold text-lg text-[var(--color-text-primary)]">
        {title}
      </h1>
      <div className="flex items-center gap-3">
        {/* 铃铛 */}
        <div className="relative">
          <button
            type="button"
            onClick={() =>
              setOpenMenu((s) => (s === "bell" ? "none" : "bell"))
            }
            className="w-9 h-9 grid place-items-center rounded-lg hover:bg-[var(--color-bg-muted)] transition-colors"
            aria-label="通知"
          >
            <Bell className="w-[18px] h-[18px] text-[var(--color-text-secondary)]" />
          </button>
          {openMenu === "bell" && (
            <Dropdown align="right">
              <div className="px-4 py-3 flex flex-col gap-2 min-w-[240px]">
                <span className="text-[13px] font-medium text-[var(--color-text-primary)] font-body">
                  通知
                </span>
                <span className="text-[12px] text-[var(--color-text-tertiary)] font-body">
                  暂无新通知
                </span>
              </div>
            </Dropdown>
          )}
        </div>

        {/* 用户头像 */}
        <div className="relative">
          <button
            type="button"
            onClick={() =>
              setOpenMenu((s) => (s === "user" ? "none" : "user"))
            }
            className="w-8 h-8 rounded-full bg-[var(--color-bg-subtle)] hover:bg-[var(--color-border-subtle)] flex items-center justify-center text-[12px] font-heading font-semibold transition-colors"
            aria-label="个人信息"
          >
            {initials}
          </button>
          {openMenu === "user" && (
            <Dropdown align="right">
              <div className="px-4 py-3 flex flex-col gap-1 border-b border-[var(--color-border-subtle)] min-w-[220px]">
                <span className="text-[13px] font-medium text-[var(--color-text-primary)] font-body truncate">
                  {user?.email ?? "未登录"}
                </span>
                <span className="text-[12px] text-[var(--color-text-tertiary)] font-body capitalize">
                  {formatRoleLabel(user?.role)}
                </span>
              </div>
              <button
                type="button"
                onClick={() => void openRecruitmentContact()}
                className="flex items-center gap-2 w-full px-4 py-2.5 text-[13px] text-[var(--color-text-primary)] hover:bg-[var(--color-bg-muted)] font-body transition-colors"
              >
                <Contact className="w-4 h-4" />
                招聘联系人
              </button>
              <button
                type="button"
                onClick={openChangePassword}
                className="flex items-center gap-2 w-full px-4 py-2.5 text-[13px] text-[var(--color-text-primary)] hover:bg-[var(--color-bg-muted)] font-body transition-colors"
              >
                <KeyRound className="w-4 h-4" />
                修改密码
              </button>
              <button
                type="button"
                onClick={() => {
                  setOpenMenu("none");
                  logout();
                  navigate("/login", { replace: true });
                }}
                className="flex items-center gap-2 w-full px-4 py-2.5 text-[13px] text-[var(--color-text-primary)] hover:bg-[var(--color-bg-muted)] font-body transition-colors"
              >
                <LogOut className="w-4 h-4" />
                登出
              </button>
            </Dropdown>
          )}
        </div>
      </div>

      {/* 点空白处关菜单 */}
      {openMenu !== "none" && (
        <div
          className="fixed inset-0 z-30"
          onClick={() => setOpenMenu("none")}
          aria-hidden
        />
      )}
      <Modal
        open={contactOpen}
        onClose={() => setContactOpen(false)}
        title="招聘联系人"
        description="用于您创建的候选人面试邀请和录用通知"
        footer={
          <>
            <Button
              type="button"
              variant="secondary"
              onClick={() => setContactOpen(false)}
            >
              取消
            </Button>
            <Button
              type="button"
              disabled={contactLoading || contactSubmitting}
              onClick={() => void submitRecruitmentContact()}
            >
              {contactSubmitting ? "保存中…" : "保存"}
            </Button>
          </>
        }
      >
        <div className="flex flex-col gap-4 pb-4">
          <Input
            label="联系人姓名"
            value={contactName}
            onChange={(event) => setContactName(event.target.value)}
            placeholder="例如：王老师"
            disabled={contactLoading}
          />
          <Input
            label="联系电话"
            type="tel"
            value={contactPhone}
            onChange={(event) => setContactPhone(event.target.value)}
            placeholder="请输入候选人可联系的电话"
            disabled={contactLoading}
            onKeyDown={(event) => {
              if (event.key === "Enter") void submitRecruitmentContact();
            }}
          />
          {contactError && (
            <p className="text-[13px] text-[var(--color-danger)] bg-[var(--color-danger-soft)] px-3 py-2 rounded-lg font-body">
              {contactError}
            </p>
          )}
        </div>
      </Modal>
      <Modal
        open={changePasswordOpen}
        onClose={() => setChangePasswordOpen(false)}
        title="修改密码"
        description="修改成功后需要重新登录"
        footer={
          <>
            <Button
              type="button"
              variant="secondary"
              onClick={() => setChangePasswordOpen(false)}
            >
              取消
            </Button>
            <Button
              type="button"
              disabled={passwordSubmitting}
              onClick={submitChangePassword}
            >
              {passwordSubmitting ? "保存中…" : "保存新密码"}
            </Button>
          </>
        }
      >
        <div className="flex flex-col gap-4 pb-4">
          <Input
            label="当前密码"
            type="password"
            autoComplete="current-password"
            value={currentPassword}
            onChange={(e) => setCurrentPassword(e.target.value)}
            placeholder="请输入当前密码"
          />
          <Input
            label="新密码"
            type="password"
            autoComplete="new-password"
            value={newPassword}
            onChange={(e) => setNewPassword(e.target.value)}
            placeholder="至少 8 位"
          />
          <Input
            label="确认新密码"
            type="password"
            autoComplete="new-password"
            value={confirmPassword}
            onChange={(e) => setConfirmPassword(e.target.value)}
            placeholder="再次输入新密码"
            onKeyDown={(e) => {
              if (e.key === "Enter") void submitChangePassword();
            }}
          />
          {passwordError && (
            <p className="text-[13px] text-[var(--color-danger)] bg-[var(--color-danger-soft)] px-3 py-2 rounded-lg font-body">
              {passwordError}
            </p>
          )}
        </div>
      </Modal>
    </header>
  );
}

function Dropdown({
  children,
  align = "right",
}: {
  children: React.ReactNode;
  align?: "left" | "right";
}) {
  return (
    <div
      className={`absolute top-[calc(100%+6px)] ${
        align === "right" ? "right-0" : "left-0"
      } z-40 bg-white rounded-xl border border-[var(--color-border-subtle)] shadow-[0_8px_24px_rgba(15,17,21,0.08)] overflow-hidden`}
      onClick={(e) => e.stopPropagation()}
    >
      {children}
    </div>
  );
}
