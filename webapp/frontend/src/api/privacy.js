import request from './request'

// R43 隐私脱敏与来源合规
export const getPrivacy = (pid) => request.get(`/projects/${pid}/privacy`)
export const savePrivacy = (pid, data) => request.put(`/projects/${pid}/privacy`, data)
export const redactPreview = (data) => request.post('/privacy/redact-preview', data)
export const getPrivacyTerms = (pid) => request.get('/privacy/terms', { params: { project_id: pid } })
export const getProjectSources = (pid) => request.get(`/projects/${pid}/sources`)
