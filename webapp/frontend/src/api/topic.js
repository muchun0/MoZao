import request from './request'

// R35 选题方案（开关 topic_solution 关闭时后端统一 404）
export const listTopics = (params) => request.get('/topics', { params })
export const proposeTopic = (data) => request.post('/topics/propose', data)
export const expandTopic = (id, data) => request.post(`/topics/${id}/expand`, data)
export const validateTopic = (id, data) => request.post(`/topics/${id}/validate`, data)
export const createProjectFromTopic = (id, data) => request.post(`/topics/${id}/create-project`, data)
