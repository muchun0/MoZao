import request from './request'

// R41 创作资产包（开关 asset_pack 关闭时后端统一 404）
export const listAssets = (type) => request.get('/assets', { params: { type } })
export const getAsset = (id) => request.get(`/assets/${id}`)
export const distillAssets = (data) => request.post('/assets/distill', data)
export const updateAsset = (id, data) => request.put(`/assets/${id}`, data)
export const deleteAsset = (id, force) => request.delete(`/assets/${id}`, { params: { force: !!force } })
export const applyAsset = (id, data) => request.post(`/assets/${id}/apply`, data)
export const exportAsset = (id) => request.get(`/assets/${id}/export`, { responseType: 'blob' })
export const importAsset = (formData) => request.post('/assets/import', formData, {
  headers: { 'Content-Type': 'multipart/form-data' },
})
