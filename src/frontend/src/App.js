import React from 'react';
import { BrowserRouter as Router, Routes, Route, Navigate } from 'react-router-dom';
import { ThemeProvider, createTheme } from '@mui/material/styles';
import CssBaseline from '@mui/material/CssBaseline';
import Login from './pages/Login';
import Dashboard from './pages/Dashboard';
import TemperatureLogs from './pages/TemperatureLogs';
import Products from './pages/Products';
import UsageReport from './pages/UsageReport';
import CleaningPlan from './pages/CleaningPlan';
import AIChat from './pages/AIChat';
import Help from './pages/Help';
import MaterialReception from './pages/MaterialReception';
import Configuration from './pages/Configuration';
import UserManagement from './pages/UserManagement';
import Layout from './components/Layout';
import { AuthProvider, useAuth } from './services/AuthContext';
import { LanguageProvider } from './contexts/LanguageContext';
import { BASE_PATH } from './basePath';

const theme = createTheme({
  palette: {
    primary: {
      main: '#1976d2',
    },
    secondary: {
      main: '#dc004e',
    },
  },
});

function ProtectedRoute({ children, adminOnly = false }) {
  const { user, loading } = useAuth();
  if (loading) {
    return <div>Loading...</div>;
  }
  if (!user) {
    return <Navigate to="/login" />;
  }
  if (adminOnly && user.role !== 'admin') {
    return <Navigate to="/" />;
  }
  return children;
}

function App() {
  return (
    <ThemeProvider theme={theme}>
      <CssBaseline />
      <LanguageProvider>
        <AuthProvider>
          <Router basename={BASE_PATH || undefined}>
          <Routes>
            <Route path="/login" element={<Login />} />
            <Route path="/sso/callback" element={<Login />} />
            <Route path="/" element={
              <ProtectedRoute>
                <Layout>
                  <Dashboard />
                </Layout>
              </ProtectedRoute>
            } />
            <Route path="/temperature-logs" element={
              <ProtectedRoute>
                <Layout>
                  <TemperatureLogs />
                </Layout>
              </ProtectedRoute>
            } />
            <Route path="/products" element={
              <ProtectedRoute>
                <Layout>
                  <Products />
                </Layout>
              </ProtectedRoute>
            } />
            <Route path="/usage-report" element={
              <ProtectedRoute>
                <Layout>
                  <UsageReport />
                </Layout>
              </ProtectedRoute>
            } />
            <Route path="/cleaning-plan" element={
              <ProtectedRoute>
                <Layout>
                  <CleaningPlan />
                </Layout>
              </ProtectedRoute>
            } />
            <Route path="/ai-chat" element={
              <ProtectedRoute>
                <Layout>
                  <AIChat />
                </Layout>
              </ProtectedRoute>
            } />
            <Route path="/help" element={
              <ProtectedRoute>
                <Layout>
                  <Help />
                </Layout>
              </ProtectedRoute>
            } />
            <Route path="/material-reception" element={
              <ProtectedRoute>
                <Layout>
                  <MaterialReception />
                </Layout>
              </ProtectedRoute>
            } />
            <Route path="/configuration" element={
              <ProtectedRoute>
                <Layout>
                  <Configuration />
                </Layout>
              </ProtectedRoute>
            } />
            <Route path="/admin/users" element={
              <ProtectedRoute adminOnly>
                <Layout>
                  <UserManagement />
                </Layout>
              </ProtectedRoute>
            } />
            {/* Catch-all route for any other paths with SSO tokens */}
            <Route path="*" element={<Login />} />
          </Routes>
          </Router>
        </AuthProvider>
      </LanguageProvider>
    </ThemeProvider>
  );
}

export default App;