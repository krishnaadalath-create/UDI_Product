import { NavLink, Navigate, Route, Routes, useLocation } from "react-router-dom";
import { useAuth } from "./auth";
import { LoginPage, SsoLanding } from "./pages/Login";
import { SsoPage } from "./pages/Sso";
import { FlowsPage } from "./pages/Flows";
import { DesignerPage } from "./pages/Designer";
import { SimpleMapperPage } from "./pages/SimpleMapper";
import { ConnectionsPage } from "./pages/Connections";
import { ExecutionsPage, ExecutionDetailPage } from "./pages/Executions";
import { AuditPage } from "./pages/Audit";
import { WorkersPage } from "./pages/Workers";
import { SchedulesPage } from "./pages/Schedules";
import { NotificationsPage } from "./pages/Notifications";
import { FusionTemplatesPage } from "./pages/FusionTemplates";
import { AgentsPage } from "./pages/Agents";
import { ApprovalsPage } from "./pages/Approvals";
import { UsersPage } from "./pages/Users";
import { MappingTemplatesPage } from "./pages/MappingTemplates";
import { AccountPage } from "./pages/Account";
import { DashboardPage } from "./pages/Dashboard";
import { LicenceBanner, LicencePage } from "./pages/Licence";
import { PromotionPage } from "./pages/Promotion";
import { FilesPage } from "./pages/Files";
import { api, type LicenceInfo } from "./api";
import { useEffect, useState } from "react";

export function App() {
  const { me, loading, logout, can } = useAuth();
  const [lic, setLic] = useState<LicenceInfo | null>(null);
  const loc = useLocation();
  useEffect(() => {
    if (!me) return;
    const load = () => api<LicenceInfo>("/licence").then(setLic).catch(() => setLic(null));
    load(); const t = setInterval(load, 60000); window.addEventListener("licence-changed", load);
    return () => { clearInterval(t); window.removeEventListener("licence-changed", load); };
  }, [me]);
  if (loading) return <div className="center">Loading…</div>;
  if (!me) return loc.pathname === "/login/sso" ? <SsoLanding /> : <LoginPage />;
  return (
    <div className="shell">
      <nav className="side" aria-label="Main navigation">
        <div className="brand">UDI<small>Universal Data Integrator</small></div>
        <NavLink to="/dashboard">Dashboard</NavLink>
        <NavLink to="/integrations">Integrations</NavLink>
        {can("flow.read") && <NavLink to="/promotion">Promotion</NavLink>}
        {can("file.read") && <NavLink to="/files">Files</NavLink>}
        <NavLink to="/connections">Connections</NavLink>
        {can("flow.read") && <NavLink to="/mapping-templates">Mapping templates</NavLink>}
        {can("flow.read") && <NavLink to="/fusion-templates">Fusion templates</NavLink>}
        <NavLink to="/approvals">Approvals</NavLink>
        <NavLink to="/schedules">Schedules</NavLink>
        <NavLink to="/executions">Executions</NavLink>
        {can("agent.manage") && <NavLink to="/agents">Agents</NavLink>}
        {can("notification.manage") && <NavLink to="/notifications">Notifications</NavLink>}
        {can("env.manage") && <NavLink to="/workers">Workers</NavLink>}
        {can("user.manage") && <NavLink to="/users">Users</NavLink>}
        {can("sso.manage") && <NavLink to="/sso">Single sign-on</NavLink>}
        <NavLink to="/licence">Licence</NavLink>
        {can("audit.read") && <NavLink to="/audit">Audit</NavLink>}
        <div className="spacer" />
        <NavLink className="who" to="/account">{me.email}<br /><small>{[...new Set(me.roles.map((r) => r.role))].join(", ")}</small></NavLink>
        <button className="link" onClick={logout}>Sign out</button>
      </nav>
      <main className="main">
        <LicenceBanner info={lic} />
        <Routes>
          <Route path="/" element={<Navigate to="/dashboard" replace />} />
          <Route path="/login/*" element={<Navigate to="/" replace />} />
          <Route path="/dashboard" element={<DashboardPage />} />
          <Route path="/licence" element={<LicencePage />} />
          <Route path="/promotion" element={<PromotionPage />} />
          <Route path="/files" element={<FilesPage />} />
          <Route path="/integrations" element={<FlowsPage />} />
          <Route path="/integrations/:code" element={<DesignerPage />} />
          <Route path="/integrations/:code/simple" element={<SimpleMapperPage />} />
          <Route path="/mapping-templates" element={<MappingTemplatesPage />} />
          <Route path="/fusion-templates" element={<FusionTemplatesPage />} />
          <Route path="/connections" element={<ConnectionsPage />} />
          <Route path="/schedules" element={<SchedulesPage />} />
          <Route path="/executions" element={<ExecutionsPage />} />
          <Route path="/executions/:id" element={<ExecutionDetailPage />} />
          <Route path="/approvals" element={<ApprovalsPage />} />
          <Route path="/account" element={<AccountPage />} />
          <Route path="/users" element={can("user.manage") ? <UsersPage /> : <Navigate to="/" replace />} />
          <Route path="/sso" element={can("sso.manage") ? <SsoPage /> : <Navigate to="/" replace />} />
          <Route path="/agents" element={can("agent.manage") ? <AgentsPage /> : <Navigate to="/" replace />} />
          <Route path="/notifications" element={can("notification.manage") ? <NotificationsPage /> : <Navigate to="/" replace />} />
          <Route path="/workers" element={can("env.manage") ? <WorkersPage /> : <Navigate to="/" replace />} />
          <Route path="/audit" element={can("audit.read") ? <AuditPage /> : <Navigate to="/" replace />} />
          <Route path="*" element={<div className="page"><h1>Not found</h1></div>} />
        </Routes>
      </main>
    </div>
  );
}
