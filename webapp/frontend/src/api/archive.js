import request from './request'

// R37 设定档案与素材库（开关 author_archive 关闭时后端统一 404）
export const listArchive = (id, params) => request.get(`/projects/${id}/author-archive`, { params })
export const getArchiveEntity = (id, eid) => request.get(`/projects/${id}/author-archive/${eid}`)
export const createArchiveEntity = (id, data) => request.post(`/projects/${id}/author-archive`, data)
export const updateArchiveEntity = (id, eid, data) => request.put(`/projects/${id}/author-archive/${eid}`, data)
export const deleteArchiveEntity = (id, eid, expectedVersion) => request.delete(
  `/projects/${id}/author-archive/${eid}`,
  { params: { expected_version: expectedVersion } }
)
export const mergeArchive = (id, data) => request.post(`/projects/${id}/author-archive/merge`, data)
export const rebuildArchive = (id) => request.post(`/projects/${id}/author-archive/rebuild`)
export const exportArchive = (id, format) => request.get(
  `/projects/${id}/author-archive/export`,
  { params: { format }, responseType: 'blob' }
)
export const importArchive = (id, data) => request.post(`/projects/${id}/author-archive/import`, data)

// 素材库
export const listMaterials = (id) => request.get(`/projects/${id}/materials`)
export const getMaterial = (id, mid) => request.get(`/projects/${id}/materials/${mid}`)
export const importMaterial = (id, formData) => request.post(`/projects/${id}/materials`, formData, {
  headers: { 'Content-Type': 'multipart/form-data' },
})
export const adoptMaterial = (id, mid, data) => request.post(`/projects/${id}/materials/${mid}/adopt`, data)
