import request from './request'

// R36 分层润色与选句批注核销
export const createPolish = (pid, no, data) =>
  request.post(`/projects/${pid}/chapters/${no}/polish`, data)
export const getPolishSession = (pid, sid) =>
  request.get(`/projects/${pid}/polish/${sid}`)
export const acceptPolishItem = (pid, sid, iid) =>
  request.post(`/projects/${pid}/polish/${sid}/items/${iid}/accept`, {})
export const rejectPolishItem = (pid, sid, iid, reason = '') =>
  request.post(`/projects/${pid}/polish/${sid}/items/${iid}/reject`, { reason })
export const applyPolish = (pid, sid) =>
  request.post(`/projects/${pid}/polish/${sid}/apply`, {})
export const checkPolishRules = (pid, no, data = {}) =>
  request.post(`/projects/${pid}/chapters/${no}/rules-check`, data)
export const compressChapter = (pid, no, data) =>
  request.post(`/projects/${pid}/chapters/${no}/compress`, data)
export const expandChapter = (pid, no, data) =>
  request.post(`/projects/${pid}/chapters/${no}/expand`, data)
export const getPolishReport = (pid, no) =>
  request.get(`/projects/${pid}/chapters/${no}/ai-report`)
export const getPolishLedger = (pid, params = {}) =>
  request.get(`/projects/${pid}/polish/ledger`, { params })
