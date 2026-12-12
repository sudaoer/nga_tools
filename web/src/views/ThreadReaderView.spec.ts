import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  clearPostOverlay,
  fetchPostOverlay,
  fetchPosts,
  fetchThread,
  fetchThreads,
  savePostOverlay,
} from '../api'
import type { PostItem, PostOverlayDetail, ThreadSummary } from '../types'
import ThreadReaderView from './ThreadReaderView.vue'

vi.mock('../api', () => ({
  fetchThreads: vi.fn(),
  fetchThread: vi.fn(),
  fetchPosts: vi.fn(),
  fetchPostOverlay: vi.fn(),
  previewPostOverlay: vi.fn(),
  savePostOverlay: vi.fn(),
  clearPostOverlay: vi.fn(),
}))

const thread: ThreadSummary = {
  tid: 101,
  aid: 201,
  aidKey: '201',
  dirName: '101_201',
  status: 'ready',
  message: null,
  statsLoaded: true,
  threadName: '测试',
  subject: null,
  author: null,
  link: null,
  replies: null,
  postdate: null,
  lastpost: null,
  postCount: 2,
  bodyWordCount: null,
  bodyChineseCharCount: null,
  bodyWordPostCount: null,
  minLou: 1,
  maxLou: 2,
  pageCount: 1,
  updatedAt: null,
  authorUpdatedAt: null,
  hasWarnings: false,
}

function detail(lou: number): PostOverlayDetail {
  return { lou, floorLabel: `${lou}楼`, hasOverlay: true, bbcode: `${lou}楼正文`, html: null }
}

const items: PostItem[] = [1, 2].map((lou) => ({
  lou,
  pid: lou,
  versionId: lou,
  manualVersion: false,
  authorName: null,
  authorUid: null,
  postdate: null,
  floorLabel: detail(lou).floorLabel,
  html: detail(lou).bbcode,
  emptyReason: null,
  hasOverlay: true,
}))

let wrapper: ReturnType<typeof mount>

beforeEach(async () => {
  window.history.replaceState(null, '', '/threads')
  vi.mocked(fetchThreads).mockResolvedValue([thread])
  vi.mocked(fetchThread).mockResolvedValue(thread)
  vi.mocked(fetchPosts).mockImplementation(async (_tid, _aid, query) => ({
    items, slots: items, total: 2, offset: 0, limit: 20,
    page: query.page, pageSize: 20, pageStartLou: 1, pageEndLou: 2,
    totalPages: 1, postCount: 2, matchingPostCount: 2, maxLou: 2,
  }))
  vi.mocked(fetchPostOverlay).mockImplementation(async (_tid, _aid, lou) => detail(lou))
  wrapper = mount(ThreadReaderView)
  await flushPromises()
})

afterEach(() => {
  wrapper.unmount()
  vi.resetAllMocks()
  window.history.replaceState(null, '', '/threads')
})

describe('帖子阅读器', () => {
  it('从匹配结果第一页开始筛选楼层', async () => {
    vi.mocked(fetchPosts).mockClear()
    await wrapper.get('input[placeholder="起始楼"]').setValue('100')
    await wrapper.get('input[placeholder="结束楼"]').setValue('149')
    await wrapper.get('.post-toolbar').trigger('submit')
    expect(fetchPosts).toHaveBeenLastCalledWith(101, '201', {
      page: 1, q: '', louFrom: '100', louTo: '149',
    })
    expect(new URLSearchParams(window.location.search).get('lou_from')).toBe('100')
  })

  it('早先打开的楼层最后返回时仍然保存当前楼层的正文', async () => {
    const pending = Promise.withResolvers<PostOverlayDetail>()
    vi.mocked(fetchPostOverlay).mockReturnValueOnce(pending.promise)
    vi.mocked(savePostOverlay).mockResolvedValue(detail(2))
    const buttons = wrapper.findAll('.overlay-edit-button')
    await buttons[0].trigger('click')
    await buttons[1].trigger('click')
    await flushPromises()
    pending.resolve(detail(1))
    await flushPromises()

    expect(wrapper.get<HTMLTextAreaElement>('textarea').element.value).toBe('2楼正文')
    await wrapper.get('.overlay-editor').trigger('submit')
    expect(savePostOverlay).toHaveBeenCalledWith(101, '201', 2, '2楼正文')
  })

  it('同一楼关闭重开后旧请求失败不会启用保存', async () => {
    const first = Promise.withResolvers<PostOverlayDetail>()
    const second = Promise.withResolvers<PostOverlayDetail>()
    vi.mocked(fetchPostOverlay)
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise)
    await wrapper.get('.overlay-edit-button').trigger('click')
    await wrapper.get('.overlay-editor-header button').trigger('click')
    await wrapper.get('.overlay-edit-button').trigger('click')
    first.reject(new Error('旧请求失败'))
    await flushPromises()
    expect(wrapper.get<HTMLButtonElement>('.overlay-editor button[type=submit]').element.disabled).toBe(true)
    expect(wrapper.text()).not.toContain('旧请求失败')
    second.resolve(detail(1))
    await flushPromises()
    expect(wrapper.get<HTMLTextAreaElement>('textarea').element.value).toBe('1楼正文')
  })

  it('清除完成后保留后来打开的楼层', async () => {
    const pending = Promise.withResolvers<PostOverlayDetail>()
    vi.mocked(clearPostOverlay).mockReturnValueOnce(pending.promise)
    const buttons = wrapper.findAll('.overlay-edit-button')
    await buttons[0].trigger('click')
    await flushPromises()
    await wrapper.get('.overlay-editor-actions button:last-child').trigger('click')
    await buttons[1].trigger('click')
    pending.resolve(detail(1))
    await flushPromises()
    expect(clearPostOverlay).toHaveBeenCalledWith(101, '201', 1)
    expect(wrapper.get<HTMLTextAreaElement>('textarea').element.value).toBe('2楼正文')
  })
})
