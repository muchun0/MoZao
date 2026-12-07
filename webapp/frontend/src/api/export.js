import request from './request'

// R42 发布导出增强与复盘（开关 export_preset / export_review 关闭时后端统一 404）
export const listExportPresets = (id) => request.get(`/projects/${id}/export/presets`)
export const saveExportPreset = (id, data) => request.post(`/projects/${id}/export/presets`, data)
export const checkExport = (id, data) => request.post(`/projects/${id}/export/check`, data)
// 发布包为 zip 二进制流
export const exportBundle = (id, data) => request.post(`/projects/${id}/export`, data, {
  responseType: 'blob',
})
export const importReadingStats = (id, formData) => request.post(`/projects/${id}/reading-stats`, formData, {
  headers: { 'Content-Type': 'multipart/form-data' },
})
export const getReadingStats = (id) => request.get(`/projects/${id}/reading-stats`)
