/// <reference types="vite/client" />

import { createBrowserRouter, Navigate, type RouteObject } from "react-router-dom";
import { Login } from "@/pages/Login";
import { FeishuModelSettingsGate, FeishuRecruitment, FeishuRecruitmentLayout, FeishuRecruitmentLogin, FeishuSettingsLayout } from "@/pages/FeishuRecruitment";
import { FeishuRecruitmentAssistant } from "@/pages/FeishuRecruitmentAssistant";
import { FeishuApplications, FeishuInterviews } from "@/pages/FeishuRecruitmentPipeline";
import { FeishuConnectionSettings, FeishuMailboxSettings } from "@/pages/FeishuRecruitmentSettings";
import { FeishuDemands, FeishuOfferTemplates } from "@/pages/FeishuRecruitmentBusiness";
import { Dashboard } from "@/pages/Dashboard";
import { LLMSettings } from "@/pages/LLMSettings";
import { EmailSettings } from "@/pages/EmailSettings";
import { Jobs } from "@/pages/Jobs";
import { Demands } from "@/pages/Demands";
import { JobDetail } from "@/pages/JobDetail";
import { JobMatches } from "@/pages/JobMatches";
import { ResumeLibrary } from "@/pages/ResumeLibrary";
import { Interviews } from "@/pages/Interviews";
import { InterviewReport } from "@/pages/InterviewReport";
import { Reports } from "@/pages/Reports";
import { TeamSettings } from "@/pages/TeamSettings";
import { AuditCenter } from "@/pages/AuditCenter";
import { SsoCallback } from "@/pages/SsoCallback";
import { SsoSettings } from "@/pages/SsoSettings";
import { TalentPool } from "@/pages/TalentPool";
import { TalentDetail } from "@/pages/TalentDetail";
import { QuestionSets } from "@/pages/QuestionSets";
import { QuestionSetDetail } from "@/pages/QuestionSetDetail";
import { QuestionLibrary } from "@/pages/QuestionLibrary";
import { Analytics } from "@/pages/Analytics";
import { CandidateInvite } from "@/pages/CandidateInvite";
import { CandidateSession } from "@/pages/CandidateSession";
import { CandidateDone } from "@/pages/CandidateDone";
import { SmtpSettings } from "@/pages/SmtpSettings";
import { VoiceSettings } from "@/pages/VoiceSettings";
import { WeComSettings } from "@/pages/WeComSettings";
import { OfferResponse } from "@/pages/OfferResponse";
import { AppShell } from "@/components/layout/AppShell";

export const isFeishuRecruitment = import.meta.env.VITE_RECRUITMENT_SOURCE === "feishu";

const legacyRecruitmentRoutes: RouteObject[] = [
  { path: "/login", element: <Login /> },
  { path: "/login/sso-callback", element: <SsoCallback /> },
  // 候选人邀请绑定旧站后端和旧库，独立的飞书工作台不接管这些链接。
  { path: "/i/:token", element: <CandidateInvite /> },
  { path: "/i/:token/session", element: <CandidateSession /> },
  { path: "/i/:token/done", element: <CandidateDone /> },
  { path: "/o/:token", element: <OfferResponse /> },
  {
    path: "/",
    element: <AppShell />,
    children: [
      { index: true, element: <Dashboard /> },
      { path: "resumes", element: <ResumeLibrary /> },
      { path: "talents", element: <TalentPool /> },
      { path: "talents/:id", element: <TalentDetail /> },
      { path: "jobs", element: <Jobs /> },
      { path: "demands", element: <Demands /> },
      { path: "jobs/:id", element: <JobDetail /> },
      { path: "jobs/:id/matches", element: <JobMatches /> },
      { path: "interviews", element: <Interviews /> },
      { path: "interviews/:id/report", element: <InterviewReport /> },
      { path: "question-sets", element: <QuestionSets /> },
      { path: "question-sets/:id", element: <QuestionSetDetail /> },
      { path: "question-library", element: <QuestionLibrary /> },
      { path: "reports", element: <Reports /> },
      { path: "analytics", element: <Analytics /> },
      { path: "settings/llm", element: <LLMSettings /> },
      { path: "settings/email", element: <EmailSettings /> },
      { path: "settings/smtp", element: <SmtpSettings /> },
      { path: "settings/wecom", element: <WeComSettings /> },
      { path: "settings/voice", element: <VoiceSettings /> },
      { path: "settings/team", element: <TeamSettings /> },
      { path: "settings/sso", element: <SsoSettings /> },
      { path: "settings/audit", element: <AuditCenter /> },
    ],
  },
];

export const router = createBrowserRouter([
  // 飞书模式下，旧后台链接由兜底路由回到简历收件箱。
  ...(isFeishuRecruitment
    ? [
        { path: "/login", element: <FeishuRecruitmentLogin /> },
        {
          path: "/",
          element: <FeishuRecruitmentLayout />,
          children: [
            { index: true, element: <FeishuRecruitment /> },
            { path: "applications", element: <FeishuApplications /> },
            { path: "interviews", element: <FeishuInterviews /> },
            { path: "demands", element: <FeishuDemands /> },
            {
              path: "settings",
              element: <FeishuSettingsLayout />,
              children: [
                { index: true, element: <Navigate to="feishu" replace /> },
                { path: "feishu", element: <FeishuConnectionSettings /> },
                { path: "email", element: <FeishuMailboxSettings /> },
                { path: "offer-templates", element: <FeishuOfferTemplates /> },
                {
                  element: <FeishuModelSettingsGate />,
                  children: [{ path: "llm", element: <LLMSettings apiPrefix="/api/feishu-recruitment/llm" shared /> }],
                },
              ],
            },
            { path: "assistant", element: <FeishuRecruitmentAssistant /> },
          ],
        },
      ]
    : legacyRecruitmentRoutes),
  { path: "*", element: <Navigate to="/" replace /> },
]);
