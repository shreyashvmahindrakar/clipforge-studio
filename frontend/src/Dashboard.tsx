import { useEffect, useState, type FormEvent } from 'react'

type Health = { status: string; version: string; database: string }
type Capabilities = { phase: number; available: string[]; planned: string[] }
type Job = { id: string; source_uri: string; platform: string; capabilities: { is_live?: boolean; duration_seconds?: number }; state: string; segment_count: number; worker_online: boolean; last_error: string | null; candidate_min_seconds: number; candidate_max_seconds: number; auto_render_limit: number; auto_highlight_limit: number; captured_end_seconds: number; highlight_selection: { selected_candidate_ids: string[]; reason: string | null; coverage_fraction: number | null } | null; editorial_review: { state: string; reason?: string; reviewed_count?: number; total_count?: number } | null; failure_phase: 'analysis' | 'render' | null; source_retention_days: number }
type Segment = { sequence: number; analysis_state: string; analysis_error: string | null }
type AnalysisSummary = { total_segments: number; completed: number; failed: number; pending: number; running: number }
type Event = { start_seconds: number; end_seconds: number; category: string; evidence: Record<string, unknown> }
type Transcript = { id: string; start_seconds: number; end_seconds: number; text: string; language: string | null; confidence: number | null }
type Candidate = { id: string; job_id: string; start_seconds: number; end_seconds: number; category: string; score: number | null; reasons: string[]; score_breakdown: { components?: Record<string, number>; penalties?: { reason: string; points: number }[]; highlight_selection?: { selected: boolean; reason: string; rank: number | null }; editorial_review?: { state: string; summary?: string; event_type?: string; key_line?: string; concrete_evidence?: string; confidence?: number } }; evidence_event_ids: string[]; status: string }
type Region = { x: number; y: number; width: number; height: number }
type Layout = { profile_id: string | null; facecam_region: Region | null; gameplay_region: Region; protected_regions: Region[]; confidence: number | null; user_confirmed: boolean; method: string | null; sample_available: boolean; facecam_layout: 'adaptive' | 'top' }
type LayoutMode = 'gameplay_full' | 'gameplay_with_facecam' | 'vertical_split' | 'facecam_reaction' | 'reaction_strip' | 'facecam_top'
type LayoutCut = { start: number; end: number; mode: LayoutMode; facecam_region: Region | null; protected_regions: Region[]; gameplay_focus?: { start_x: number; end_x: number; safe_margin?: number } | null; reason: string }
type Transition = { kind: 'crossfade'; at: number; duration: number }
type EditPlan = { schema_version: number; candidate_id: string; canvas: { width: number; height: number; fps: number }; source_range: { start: number; end: number }; video_segments: LayoutCut[]; caption_style: { font_size: number; max_lines: number; position: string }; caption_overrides: { segment_id: string; text: string }[]; audio: { source: 'original'; normalise: boolean; gain_db: number }; transitions: Transition[]; effects: unknown[] }
type EditVersion = { id: string; version_number: number; change_reason: string | null; timeline: EditPlan }
type Project = { id: string; candidate_id: string; title: string; versions: EditVersion[] }
type Render = { id: string; edit_version_id: string; version_number: number; state: string; error: string | null; asset_id: string | null; quality_passed: boolean | null; quality_results: { critical?: string[]; warnings?: string[]; technical_score?: number; visual_score?: number | null; editorial_score?: number | null; human_review_required?: boolean; score_scope?: string } | null }
type YoutubeAccount = { connected: boolean; channel_id: string | null; channel_title: string | null; policy: string; daily_limit: number; notify_subscribers: boolean }
type YoutubePolicyDraft = { policy: 'PRIVATE_ONLY' | 'REVIEW_REQUIRED' | 'AUTO_UNLISTED' | 'AUTO_PUBLIC'; daily_limit: number; notify_subscribers: boolean; acknowledge_auto_public: boolean }
type PublishJob = { id: string; state: string; title: string; privacy_status: string; bytes_uploaded: number; error: string | null; video_id: string | null; processing_status: string | null; scheduled_publish_at: string | null }
type MetadataDraft = { observed_event: string; confidence: number; visual_evidence: string[]; titles: string[]; description: string; tags: string[] }
type PackagingJob = { id: string; render_job_id: string; state: string; context: { game_name?: string; creator_note?: string }; result: { draft: MetadataDraft; method: string; model: string | null; warnings: string[]; evidence: Record<string, unknown> } | null; error: string | null }
type AudienceWindow = { weekday: number; hour: number; strength: number }
type TimingPreferences = { timezone: string; windows: AudienceWindow[] }
type TimingResponse = { preferences: TimingPreferences; recommendation: { recommended_at_utc: string | null; local_label: string | null; basis: string; note: string } }
type ChannelInsights = { available: boolean; reason: string | null; examples: { title: string; views_90_days: number; average_view_percentage: number }[]; note: string }
type Metrics = { cpu_percent: number; memory_percent: number; memory_available_gb: number; disk_percent: number; disk_free_gb: number; project_storage_bytes: number; project_storage_files: number; project_storage_scan_truncated: boolean; worker_processes: Record<string, number>; states: Record<string, Record<string, number>> }
type PrunePreview = { removed: boolean; file_count: number; bytes: number; paths: string[]; limited: boolean }
type SourcePruneResult = { removed: boolean; file_count: number; removed_count: number; bytes: number; missing_count: number; limited: boolean; eligible_at: string; paths: string[] }

async function api<T>(path: string, options?: RequestInit): Promise<T> {
  const response = await fetch(path, options)
  const data: unknown = await response.json()
  if (!response.ok) {
    const rawDetail = typeof data === 'object' && data !== null && 'detail' in data ? data.detail : response.statusText
    const detail = typeof rawDetail === 'string' ? rawDetail : JSON.stringify(rawDetail)
    throw new Error(detail)
  }
  return data as T
}

export default function Dashboard() {
  const [health, setHealth] = useState<Health | null>(null)
  const [capabilities, setCapabilities] = useState<Capabilities | null>(null)
  const [jobs, setJobs] = useState<Job[]>([])
  const [source, setSource] = useState('')
  const [rights, setRights] = useState(false)
  const [targetMin, setTargetMin] = useState(25)
  const [targetMax, setTargetMax] = useState(60)
  const [editingSettingsId, setEditingSettingsId] = useState<string | null>(null)
  const [settingsMin, setSettingsMin] = useState(25)
  const [settingsMax, setSettingsMax] = useState(60)
  const [settingsRenderLimit, setSettingsRenderLimit] = useState(10)
  const [settingsHighlightLimit, setSettingsHighlightLimit] = useState(10)
  const [settingsRetentionDays, setSettingsRetentionDays] = useState(30)
  const [sourcePrune, setSourcePrune] = useState<{ jobId: string; result: SourcePruneResult } | null>(null)
  const [sourceDeleteConfirmed, setSourceDeleteConfirmed] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [selected, setSelected] = useState<Job | null>(null)
  const [segments, setSegments] = useState<Segment[]>([])
  const [analysisSummary, setAnalysisSummary] = useState<AnalysisSummary | null>(null)
  const [events, setEvents] = useState<Event[]>([])
  const [transcript, setTranscript] = useState<Transcript[]>([])
  const [candidates, setCandidates] = useState<Candidate[]>([])
  const [layout, setLayout] = useState<Layout | null>(null)
  const [faceRegion, setFaceRegion] = useState<Region | null>(null)
  const [protectedRegions, setProtectedRegions] = useState<Region[]>([])
  const [facecamLayout, setFacecamLayout] = useState<'adaptive' | 'top'>('adaptive')
  const [project, setProject] = useState<Project | null>(null)
  const [projectTranscript, setProjectTranscript] = useState<Transcript[]>([])
  const [draftPlan, setDraftPlan] = useState<EditPlan | null>(null)
  const [changeReason, setChangeReason] = useState('Adjust creator layout and captions')
  const [renders, setRenders] = useState<Render[]>([])
  const [youtube, setYoutube] = useState<YoutubeAccount | null>(null)
  const [youtubeAuthorizationUrl, setYoutubeAuthorizationUrl] = useState<string | null>(null)
  const [youtubePolicyDraft, setYoutubePolicyDraft] = useState<YoutubePolicyDraft | null>(null)
  const [publishJobs, setPublishJobs] = useState<PublishJob[]>([])
  const [publishTarget, setPublishTarget] = useState<string | null>(null)
  const [publishTitle, setPublishTitle] = useState('')
  const [publishDescription, setPublishDescription] = useState('')
  const [publishTags, setPublishTags] = useState('')
  const [publishPrivacy, setPublishPrivacy] = useState<'private' | 'unlisted' | 'public'>('private')
  const [publishApproval, setPublishApproval] = useState(false)
  const [publishAdditionalVersion, setPublishAdditionalVersion] = useState(false)
  const [metadataTarget, setMetadataTarget] = useState<string | null>(null)
  const [metadataGameName, setMetadataGameName] = useState('')
  const [metadataCreatorNote, setMetadataCreatorNote] = useState('')
  const [packagingJobs, setPackagingJobs] = useState<Record<string, PackagingJob>>({})
  const [timing, setTiming] = useState<TimingResponse | null>(null)
  const [timingDraft, setTimingDraft] = useState<TimingPreferences>({ timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC', windows: [] })
  const [insights, setInsights] = useState<ChannelInsights | null>(null)
  const [scheduleTarget, setScheduleTarget] = useState<string | null>(null)
  const [scheduleAt, setScheduleAt] = useState('')
  const [scheduleApproval, setScheduleApproval] = useState(false)
  const [metrics, setMetrics] = useState<Metrics | null>(null)
  const [prunePreview, setPrunePreview] = useState<PrunePreview | null>(null)
  const [search, setSearch] = useState('')

  async function refreshJobs() {
    try { setJobs(await api<Job[]>('/api/jobs')) } catch (cause) { setError(String(cause)) }
  }

  async function refreshYoutube() {
    try {
      const [account, uploads] = await Promise.all([
        api<YoutubeAccount>('/api/youtube/account'), api<PublishJob[]>('/api/youtube/publishing-jobs'),
      ])
      setYoutube(account)
      if (account.connected) setYoutubeAuthorizationUrl(null)
      setPublishJobs(uploads)
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
  }

  useEffect(() => {
    Promise.all([api<Health>('/api/health'), api<Capabilities>('/api/capabilities'), api<Job[]>('/api/jobs')])
      .then(([nextHealth, nextCapabilities, nextJobs]) => { setHealth(nextHealth); setCapabilities(nextCapabilities); setJobs(nextJobs) })
      .catch((cause: unknown) => setError(cause instanceof Error ? cause.message : String(cause)))
    const timer = window.setInterval(refreshJobs, 3000)
    return () => window.clearInterval(timer)
  }, [])

  useEffect(() => {
    refreshYoutube()
    const timer = window.setInterval(refreshYoutube, 10000)
    return () => window.clearInterval(timer)
  }, [])

  useEffect(() => {
    api<TimingResponse>('/api/youtube/timing').then(value => { setTiming(value); setTimingDraft(value.preferences) })
      .catch((cause: unknown) => setError(cause instanceof Error ? cause.message : String(cause)))
  }, [])

  useEffect(() => {
    const pending = Object.values(packagingJobs).filter(item => item.state === 'QUEUED' || item.state === 'RUNNING')
    if (!pending.length) return
    const timer = window.setInterval(() => {
      Promise.all(pending.map(item => api<PackagingJob>(`/api/youtube/renders/${item.render_job_id}/packaging`)))
        .then(items => setPackagingJobs(previous => ({ ...previous, ...Object.fromEntries(items.map(item => [item.render_job_id, item])) })))
        .catch(() => undefined)
    }, 3000)
    return () => window.clearInterval(timer)
  }, [packagingJobs])

  useEffect(() => {
    api<Metrics>('/api/system/metrics').then(setMetrics).catch(() => undefined)
    const timer = window.setInterval(() => api<Metrics>('/api/system/metrics').then(setMetrics).catch(() => undefined), 10000)
    return () => window.clearInterval(timer)
  }, [])

  useEffect(() => {
    if (!project) return
    const timer = window.setInterval(() => {
      api<Render[]>(`/api/projects/${project.id}/renders`).then(setRenders).catch(() => undefined)
    }, 3000)
    return () => window.clearInterval(timer)
  }, [project?.id])

  async function createJob(event: FormEvent) {
    event.preventDefault()
    setBusy(true)
    setError(null)
    try {
      await api<Job>('/api/jobs', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ source_uri: source.trim(), rights_confirmed: rights,
          candidate_min_seconds: targetMin, candidate_max_seconds: targetMax }) })
      setSource('')
      setRights(false)
      await refreshJobs()
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }

  async function command(job: Job, action: 'pause' | 'resume' | 'stop') {
    setBusy(true)
    setError(null)
    try { await api<Job>(`/api/jobs/${job.id}/${action}`, { method: 'POST' }); await refreshJobs() }
    catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }

  async function retryProcessing(job: Job) {
    setBusy(true)
    setError(null)
    try { await api<Job>(`/api/jobs/${job.id}/retry-processing`, { method: 'POST' }); await refreshJobs() }
    catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }

  async function pruneSources(job: Job, confirm: boolean) {
    setBusy(true)
    setError(null)
    try {
      const result = await api<SourcePruneResult>(`/api/jobs/${job.id}/prune-sources`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ confirm }) })
      setSourcePrune({ jobId: job.id, result })
      setSourceDeleteConfirmed(false)
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }

  async function saveJobSettings(event: FormEvent, job: Job) {
    event.preventDefault()
    setBusy(true)
    setError(null)
    try {
      await api<Job>(`/api/jobs/${job.id}/settings`, { method: 'PATCH', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ candidate_min_seconds: settingsMin, candidate_max_seconds: settingsMax,
          auto_render_limit: settingsRenderLimit, auto_highlight_limit: settingsHighlightLimit,
          source_retention_days: settingsRetentionDays }) })
      setEditingSettingsId(null)
      await refreshJobs()
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }

  async function inspect(job: Job, query = '') {
    setError(null)
    try {
      const [nextSegments, nextEvents, nextTranscript, nextCandidates, nextLayout, nextSummary] = await Promise.all([
        api<Segment[]>(`/api/jobs/${job.id}/segments?order=desc&limit=200`), api<Event[]>(`/api/jobs/${job.id}/events?order=desc&limit=200`),
        api<Transcript[]>(`/api/jobs/${job.id}/transcript?q=${encodeURIComponent(query)}&order=desc&limit=200`),
        api<Candidate[]>(`/api/jobs/${job.id}/candidates`),
        api<Layout>(`/api/jobs/${job.id}/layout`),
        api<AnalysisSummary>(`/api/jobs/${job.id}/analysis-summary`),
      ])
      setSelected(job)
      setSegments(nextSegments)
      setAnalysisSummary(nextSummary)
      setEvents(nextEvents.reverse())
      setTranscript(nextTranscript.reverse())
      setCandidates(nextCandidates)
      setLayout(nextLayout)
      setFaceRegion(nextLayout.facecam_region)
      setProtectedRegions(nextLayout.protected_regions)
      setFacecamLayout(nextLayout.facecam_layout)
      setProject(null)
      setProjectTranscript([])
      setDraftPlan(null)
      setRenders([])
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
  }

  async function generate(job: Job) {
    setBusy(true)
    setError(null)
    try {
      setCandidates(await api<Candidate[]>(`/api/jobs/${job.id}/generate-candidates`, { method: 'POST' }))
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }

  async function saveLayout(job: Job) {
    if (!layout) return
    setBusy(true)
    setError(null)
    try {
      const saved = await api<Layout>(`/api/jobs/${job.id}/layout`, { method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ facecam_region: faceRegion, gameplay_region: layout.gameplay_region,
          protected_regions: protectedRegions, facecam_layout: facecamLayout }) })
      setLayout(saved)
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }

  async function openProject(candidate: Candidate) {
    setError(null)
    try {
      const next = await api<Project>(`/api/candidates/${candidate.id}/project`)
      const latest = next.versions.at(-1)!.timeline
      const [nextRenders, speech] = await Promise.all([
        api<Render[]>(`/api/projects/${next.id}/renders`),
        api<Transcript[]>(`/api/jobs/${candidate.job_id}/transcript?start=${latest.source_range.start}&end=${latest.source_range.end}&limit=500`),
      ])
      setProject(next)
      setDraftPlan(structuredClone(latest))
      setProjectTranscript(speech.filter(item => item.start_seconds >= latest.source_range.start - 0.002 && item.end_seconds <= latest.source_range.end + 0.002))
      setRenders(nextRenders)
      setPublishTitle(next.title.slice(0, 100))
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
  }

  function setCutMode(index: number, mode: LayoutMode) {
    if (!draftPlan) return
    const cuts = draftPlan.video_segments.map((item, at) => at === index ? {
      ...item, mode, facecam_region: mode === 'gameplay_full' ? null : faceRegion,
      gameplay_focus: mode === 'gameplay_full' ? item.gameplay_focus : null,
      reason: 'Manual layout adjustment',
    } : item)
    setDraftPlan({ ...draftPlan, video_segments: cuts })
  }

  function setCutFocus(index: number, focus: LayoutCut['gameplay_focus']) {
    if (!draftPlan) return
    setDraftPlan({ ...draftPlan, video_segments: draftPlan.video_segments.map((item, at) =>
      at === index ? { ...item, gameplay_focus: focus, reason: 'Manual gameplay crop adjustment' } : item) })
  }

  function setCaptionText(segmentId: string, text: string | null) {
    if (!draftPlan) return
    const remaining = draftPlan.caption_overrides.filter(item => item.segment_id !== segmentId)
    setDraftPlan({ ...draftPlan, caption_overrides: text === null ? remaining : [...remaining, { segment_id: segmentId, text }] })
  }

  async function saveEdit() {
    if (!project || !draftPlan) return
    setBusy(true)
    setError(null)
    try {
      await api<EditVersion>(`/api/projects/${project.id}/versions`, { method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ timeline: draftPlan, change_reason: changeReason.trim(), expected_version: project.versions.at(-1)?.version_number ?? 0 }) })
      const next = await api<Project>(`/api/candidates/${project.candidate_id}/project`)
      setProject(next)
      setDraftPlan(structuredClone(next.versions.at(-1)!.timeline))
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }

  async function queueRender() {
    if (!project) return
    setBusy(true)
    setError(null)
    try {
      await api<Render>(`/api/projects/${project.id}/render`, { method: 'POST' })
      setRenders(await api<Render[]>(`/api/projects/${project.id}/renders`))
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }

  async function connectYoutube() {
    setBusy(true)
    setError(null)
    try {
      const next = await api<{ authorization_url: string }>('/api/youtube/connect', { method: 'POST' })
      setYoutubeAuthorizationUrl(next.authorization_url)
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }

  async function generatePackaging(renderId: string) {
    setBusy(true)
    setError(null)
    try {
      const next = await api<PackagingJob>(`/api/youtube/renders/${renderId}/packaging`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ game_name: metadataGameName.trim(), creator_note: metadataCreatorNote.trim() }),
      })
      setPackagingJobs(previous => ({ ...previous, [renderId]: next }))
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }

  async function saveTiming() {
    setBusy(true)
    setError(null)
    try {
      setTiming(await api<TimingResponse>('/api/youtube/timing', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(timingDraft),
      }))
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }

  async function loadInsights() {
    setBusy(true)
    setError(null)
    try { setInsights(await api<ChannelInsights>('/api/youtube/insights')) }
    catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }

  async function schedulePublication(event: FormEvent, jobId: string) {
    event.preventDefault()
    setBusy(true)
    setError(null)
    try {
      await api<PublishJob>(`/api/youtube/publishing-jobs/${jobId}/schedule-public`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ publish_at_utc: new Date(scheduleAt).toISOString(), approved_for_publication: scheduleApproval }),
      })
      setScheduleTarget(null)
      setScheduleApproval(false)
      await refreshYoutube()
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }

  async function refreshRemote(jobId: string) {
    setBusy(true)
    setError(null)
    try { await api<PublishJob>(`/api/youtube/publishing-jobs/${jobId}/refresh-remote`, { method: 'POST' }); await refreshYoutube() }
    catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }

  async function queuePublish(event: FormEvent, renderId: string) {
    event.preventDefault()
    setBusy(true)
    setError(null)
    try {
      await api<PublishJob>(`/api/youtube/renders/${renderId}/publish`, { method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ title: publishTitle.trim(), description: publishDescription,
          tags: publishTags.split(',').map(tag => tag.trim()).filter(Boolean),
          privacy_status: publishPrivacy, notify_subscribers: false,
          approved_for_external_upload: publishApproval,
          allow_additional_version: publishAdditionalVersion }) })
      setPublishTarget(null)
      setPublishApproval(false)
      setPublishAdditionalVersion(false)
      await refreshYoutube()
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }

  async function pruneTemporaries(confirm: boolean) {
    setBusy(true)
    setError(null)
    try {
      const result = await api<PrunePreview>('/api/system/prune-render-temporaries', { method: 'POST',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ confirm }) })
      setPrunePreview(confirm ? null : result)
      if (confirm) setMetrics(await api<Metrics>('/api/system/metrics'))
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }

  async function retryUpload(item: PublishJob) {
    const uncertain = item.state === 'NEEDS_REVIEW'
    if (uncertain && !window.confirm('Check the connected YouTube channel for this video first. Confirm that no duplicate was uploaded before starting a new upload session.')) return
    setBusy(true)
    setError(null)
    try {
      await api<PublishJob>(`/api/youtube/publishing-jobs/${item.id}/retry`, { method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ confirmed_no_remote_duplicate: uncertain }) })
      await refreshYoutube()
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }

  async function saveYoutubePolicy(event: FormEvent) {
    event.preventDefault()
    if (!youtubePolicyDraft) return
    setBusy(true)
    setError(null)
    try {
      await api<YoutubeAccount>('/api/youtube/policy', { method: 'PUT',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(youtubePolicyDraft) })
      setYoutubePolicyDraft(null)
      await refreshYoutube()
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }

  return <main className="min-h-screen bg-slate-950 text-slate-100"><div className="mx-auto max-w-6xl px-6 py-10">
    <header className="flex flex-col gap-3 border-b border-slate-800 pb-8 sm:flex-row sm:items-end sm:justify-between">
      <div><p className="text-xs font-semibold uppercase tracking-[0.3em] text-orange-400">Local production studio</p>
        <h1 className="mt-2 text-4xl font-bold tracking-tight">ClipForge Studio</h1>
        <p className="mt-3 text-slate-400">Capture and candidate workspace · Phase {capabilities?.phase ?? '3'}</p></div>
      <span className={`w-fit rounded-full border px-4 py-2 text-sm ${health ? 'border-emerald-700 bg-emerald-950 text-emerald-300' : 'border-amber-700 bg-amber-950 text-amber-300'}`}>
        {health ? 'API connected' : error ? 'API unavailable' : 'Checking API…'}</span>
    </header>
    {error && <div role="alert" className="mt-8 rounded-lg border border-red-800 bg-red-950 p-4 text-red-200">{error}</div>}
    <section className="mt-10 grid gap-5 md:grid-cols-3" aria-label="System status">
      <StatusCard label="Application" value={health ? `v${health.version}` : 'Waiting'} detail="Local FastAPI service" />
      <StatusCard label="Database" value={health ? 'Ready' : 'Unknown'} detail={health?.database ?? 'Migration status pending'} />
      <StatusCard label="Capture jobs" value={String(jobs.length)} detail="Persistent jobs in local storage" />
    </section>
    <section className="mt-5 rounded-xl border border-slate-800 bg-slate-900 p-5" aria-label="System resources">
      <div className="grid gap-4 text-sm sm:grid-cols-3"><p>CPU <strong className="ml-2 text-slate-100">{metrics ? `${metrics.cpu_percent.toFixed(0)}%` : '—'}</strong></p>
        <p>Memory <strong className="ml-2 text-slate-100">{metrics ? `${metrics.memory_percent.toFixed(0)}%` : '—'}</strong></p>
        <p>Disk free <strong className="ml-2 text-slate-100">{metrics ? `${metrics.disk_free_gb.toFixed(1)} GB` : '—'}</strong></p></div>
      {metrics && <p className="mt-3 text-xs text-slate-400">Project storage {(metrics.project_storage_bytes / 1e9).toFixed(2)} GB · {metrics.project_storage_files} files{metrics.project_storage_scan_truncated ? ' (partial scan)' : ''} · Workers: {Object.entries(metrics.worker_processes).map(([name, count]) => `${name} ${count}`).join(' · ')}</p>}
      <div className="mt-4 flex flex-wrap items-center gap-3"><button disabled={busy} onClick={() => pruneTemporaries(false)} className="rounded border border-slate-700 px-3 py-2 text-xs disabled:opacity-40">Scan old render temporary files</button>
        {prunePreview && <><span className="text-xs text-slate-400">{prunePreview.file_count} regenerable files · {(prunePreview.bytes / 1e6).toFixed(1)} MB</span>
          {prunePreview.file_count > 0 && <button disabled={busy} onClick={() => pruneTemporaries(true)} className="rounded border border-red-800 px-3 py-2 text-xs text-red-300 disabled:opacity-40">Remove temporary files</button>}</>}</div>
    </section>
    <section className="mt-10 rounded-xl border border-slate-800 bg-slate-900 p-6" aria-label="YouTube publishing">
      <div className="flex flex-wrap items-start justify-between gap-4"><div><h2 className="text-xl font-semibold">YouTube publishing</h2>
        <p className="mt-2 text-sm text-slate-400">{youtube?.connected ? `${youtube.channel_title} · ${youtube.policy} · ${youtube.daily_limit} uploads per day` : 'Connect your channel to upload QC-passed renders. Private uploads are the default.'}</p></div>
        <div className="flex gap-2"><button disabled={busy} onClick={connectYoutube} className="rounded border border-orange-700 px-3 py-2 text-sm text-orange-300 disabled:opacity-40">{youtube?.connected ? 'Reconnect' : 'Connect channel'}</button>
          <button onClick={refreshYoutube} className="rounded border border-slate-700 px-3 py-2 text-sm">Refresh</button></div></div>
      {youtubeAuthorizationUrl && <a href={youtubeAuthorizationUrl} target="_blank" rel="noreferrer" className="mt-3 inline-block text-sm text-orange-300 underline">Open Google consent to connect the channel</a>}
      {youtube?.connected && <div className="mt-5 rounded border border-slate-700 p-4 text-sm"><h3 className="font-medium">What your audience watches</h3>
        <p className="mt-1 text-slate-400">Read recent public video views and average percentage watched from your channel. These are context for title style, not a forecast.</p>
        <button type="button" disabled={busy} onClick={loadInsights} className="mt-3 rounded border border-cyan-800 px-3 py-2 text-cyan-300 disabled:opacity-40">Load channel insights</button>
        {insights?.reason && <p className="mt-2 text-amber-300">{insights.reason}</p>}
        {insights?.examples.map((item, at) => <p key={at} className="mt-2 text-slate-300">{item.title} · {item.views_90_days} views in 90 days · {item.average_view_percentage.toFixed(1)}% average viewed</p>)}
        {insights && <p className="mt-2 text-xs text-slate-500">{insights.note}</p>}
      </div>}
      {youtube?.connected && <div className="mt-3"><p className="text-xs text-slate-500">Channel ID {youtube.channel_id}. Manual uploads require explicit approval.</p>
        <button onClick={() => setYoutubePolicyDraft(youtubePolicyDraft ? null : { policy: youtube.policy as YoutubePolicyDraft['policy'], daily_limit: youtube.daily_limit, notify_subscribers: youtube.notify_subscribers, acknowledge_auto_public: false })} className="mt-3 rounded border border-slate-700 px-3 py-2 text-xs">{youtubePolicyDraft ? 'Close policy settings' : 'Edit upload policy'}</button>
        {youtubePolicyDraft && <form onSubmit={saveYoutubePolicy} className="mt-3 grid gap-3 rounded border border-slate-700 p-4 text-sm sm:grid-cols-2">
          <label>Policy<select value={youtubePolicyDraft.policy} onChange={event => setYoutubePolicyDraft({ ...youtubePolicyDraft, policy: event.target.value as YoutubePolicyDraft['policy'], acknowledge_auto_public: false })} className="mt-1 block w-full rounded border border-slate-700 bg-slate-950 px-3 py-2">
            <option value="PRIVATE_ONLY">Private only</option><option value="REVIEW_REQUIRED">Review required</option><option value="AUTO_UNLISTED">Automatic unlisted</option><option value="AUTO_PUBLIC">Automatic public</option></select></label>
          <label>Maximum upload jobs per UTC day<input type="number" min="1" max="20" value={youtubePolicyDraft.daily_limit} onChange={event => setYoutubePolicyDraft({ ...youtubePolicyDraft, daily_limit: Number(event.target.value) })} className="mt-1 block w-full rounded border border-slate-700 bg-slate-950 px-3 py-2" /></label>
          <label className="flex items-center gap-2"><input type="checkbox" checked={youtubePolicyDraft.notify_subscribers} onChange={event => setYoutubePolicyDraft({ ...youtubePolicyDraft, notify_subscribers: event.target.checked })} />Allow subscriber notifications</label>
          {youtubePolicyDraft.policy === 'AUTO_PUBLIC' && <label className="flex items-center gap-2 text-amber-300"><input type="checkbox" checked={youtubePolicyDraft.acknowledge_auto_public} onChange={event => setYoutubePolicyDraft({ ...youtubePolicyDraft, acknowledge_auto_public: event.target.checked })} />I authorize automatic public uploads after QC</label>}
          <p className="sm:col-span-2 text-xs text-slate-400">Automatic policies queue every QC-passed render for upload. Private only is the default.</p>
          <button disabled={busy || (youtubePolicyDraft.policy === 'AUTO_PUBLIC' && !youtubePolicyDraft.acknowledge_auto_public)} className="w-fit rounded bg-orange-500 px-4 py-2 font-semibold text-slate-950 disabled:opacity-40">Save policy</button>
        </form>}</div>}
      <div className="mt-5 rounded border border-slate-700 p-4 text-sm"><h3 className="font-medium">Audience timing</h3>
        <p className="mt-1 text-slate-400">Copy your strongest weekday and hour windows from <a href="https://studio.youtube.com/" target="_blank" rel="noreferrer" className="text-orange-300 underline">YouTube Studio → Analytics → Audience</a>. Timing may help early viewers; it does not predict long-term reach.</p>
        <div className="mt-3 flex flex-wrap items-end gap-3"><label>Time zone<input value={timingDraft.timezone} onChange={event => setTimingDraft({ ...timingDraft, timezone: event.target.value })} className="mt-1 block rounded border border-slate-700 bg-slate-950 px-3 py-2" placeholder="Asia/Kolkata" /></label>
          <button type="button" disabled={timingDraft.windows.length >= 14} onClick={() => setTimingDraft({ ...timingDraft, windows: [...timingDraft.windows, { weekday: 0, hour: 18, strength: 3 }] })} className="rounded border border-slate-700 px-3 py-2 disabled:opacity-40">Add audience window</button></div>
        {timingDraft.windows.map((window, index) => <div key={index} className="mt-3 flex flex-wrap items-end gap-2"><label>Day<select value={window.weekday} onChange={event => setTimingDraft({ ...timingDraft, windows: timingDraft.windows.map((item, at) => at === index ? { ...item, weekday: Number(event.target.value) } : item) })} className="mt-1 block rounded border border-slate-700 bg-slate-950 px-2 py-2">
          {['Monday','Tuesday','Wednesday','Thursday','Friday','Saturday','Sunday'].map((day, at) => <option key={day} value={at}>{day}</option>)}</select></label>
          <label>Hour (0–23)<input type="number" min="0" max="23" value={window.hour} onChange={event => setTimingDraft({ ...timingDraft, windows: timingDraft.windows.map((item, at) => at === index ? { ...item, hour: Number(event.target.value) } : item) })} className="mt-1 block w-24 rounded border border-slate-700 bg-slate-950 px-2 py-2" /></label>
          <label>Activity<select value={window.strength} onChange={event => setTimingDraft({ ...timingDraft, windows: timingDraft.windows.map((item, at) => at === index ? { ...item, strength: Number(event.target.value) } : item) })} className="mt-1 block rounded border border-slate-700 bg-slate-950 px-2 py-2"><option value="3">High</option><option value="2">Medium</option><option value="1">Low</option></select></label>
          <button type="button" onClick={() => setTimingDraft({ ...timingDraft, windows: timingDraft.windows.filter((_, at) => at !== index) })} className="rounded border border-red-900 px-2 py-2 text-red-300">Remove</button></div>)}
        <button type="button" disabled={busy} onClick={saveTiming} className="mt-3 rounded border border-orange-700 px-3 py-2 text-orange-300 disabled:opacity-40">Save timing preferences</button>
        {timing && <p className="mt-3 text-slate-300">{timing.recommendation.local_label ? `Next suggested window: ${timing.recommendation.local_label}. ` : ''}{timing.recommendation.note}</p>}
      </div>
      {publishJobs.length > 0 && <div className="mt-5 space-y-2"><h3 className="text-sm font-medium">Recent uploads</h3>{publishJobs.map(item => <div key={item.id} className="rounded border border-slate-700 px-3 py-2 text-sm">
        <span>{item.title} · {item.privacy_status} · {item.state}</span>{item.video_id && <a href={`https://www.youtube.com/watch?v=${encodeURIComponent(item.video_id)}`} target="_blank" rel="noreferrer" className="ml-3 text-orange-300">View on YouTube</a>}
        {item.scheduled_publish_at && <p className="mt-1 text-amber-300">Scheduled public: {new Date(item.scheduled_publish_at).toLocaleString()}</p>}
        {item.video_id && <button type="button" disabled={busy} onClick={() => refreshRemote(item.id)} className="ml-3 text-xs text-cyan-300 disabled:opacity-40">Refresh remote status</button>}
        {item.video_id && item.state === 'COMPLETED' && item.privacy_status === 'private' && !item.scheduled_publish_at && youtube?.policy === 'PRIVATE_ONLY' && <p className="mt-2 text-xs text-slate-400">For public scheduling, switch to Review required and reconnect the channel for management permission.</p>}
        {item.video_id && item.state === 'COMPLETED' && item.privacy_status === 'private' && !item.scheduled_publish_at && (youtube?.policy === 'REVIEW_REQUIRED' || youtube?.policy === 'AUTO_PUBLIC') && <div className="mt-2">
          <button type="button" onClick={() => { setScheduleTarget(scheduleTarget === item.id ? null : item.id); setScheduleAt(timing?.recommendation.recommended_at_utc ? toLocalInput(timing.recommendation.recommended_at_utc) : ''); setScheduleApproval(false) }} className="rounded border border-amber-800 px-2 py-1 text-xs text-amber-300">{scheduleTarget === item.id ? 'Close schedule' : 'Schedule public visibility'}</button>
          {scheduleTarget === item.id && <form onSubmit={event => schedulePublication(event, item.id)} className="mt-2 space-y-2 rounded border border-amber-900 p-3">
            <p className="text-amber-300">This makes the video public at the selected time. Review the clip, title, description and captions first.</p>
            <label className="block">Publication time on this computer<input type="datetime-local" required value={scheduleAt} onChange={event => setScheduleAt(event.target.value)} className="mt-1 block rounded border border-slate-700 bg-slate-950 px-2 py-2" /></label>
            {timing?.recommendation.local_label && <p className="text-xs text-slate-400">Audience window: {timing.recommendation.local_label}. {timing.recommendation.note}</p>}
            <label className="flex items-start gap-2"><input type="checkbox" checked={scheduleApproval} onChange={event => setScheduleApproval(event.target.checked)} />I reviewed this exact video and approve scheduling it for public viewing.</label>
            <button disabled={busy || !scheduleApproval || !scheduleAt} className="rounded bg-amber-600 px-3 py-2 font-medium text-slate-950 disabled:opacity-40">Schedule public video</button>
          </form>}
        </div>}
        {item.error && <p className="mt-1 text-red-300">{item.error}</p>}
        {!item.video_id && (item.state === 'FAILED' || item.state === 'NEEDS_REVIEW') && <button disabled={busy} onClick={() => retryUpload(item)} className="mt-2 rounded border border-slate-600 px-2 py-1 text-xs disabled:opacity-40">{item.state === 'NEEDS_REVIEW' ? 'Retry after checking channel' : 'Retry upload'}</button>}</div>)}</div>}
    </section>
    <section className="mt-12 grid gap-8 lg:grid-cols-[1fr_1.5fr]">
      <div><h2 className="text-xl font-semibold">Start a capture</h2>
        <p className="mt-2 text-sm text-slate-400">Enter an absolute local media path or an authorised direct HTTPS HLS URL. Run the stream worker in a separate terminal.</p>
        <form onSubmit={createJob} className="mt-5 space-y-5 rounded-xl border border-slate-800 bg-slate-900 p-6">
          <label className="block text-sm font-medium" htmlFor="source">Source path</label>
          <input id="source" value={source} onChange={event => setSource(event.target.value)} required placeholder="C:\\Media\\stream.mp4 or https://host/live.m3u8"
            className="w-full rounded-lg border border-slate-700 bg-slate-950 px-4 py-3 text-sm outline-none focus:border-orange-500" />
          <label className="flex items-start gap-3 text-sm text-slate-300"><input type="checkbox" checked={rights} onChange={event => setRights(event.target.checked)} className="mt-1" />
            <span>I own this footage or have permission to capture and use it.</span></label>
          <div className="grid grid-cols-2 gap-4"><label className="text-sm text-slate-300">Minimum clip seconds
            <input type="number" min="5" max="300" value={targetMin} onChange={event => setTargetMin(Number(event.target.value))}
              className="mt-2 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2" /></label>
            <label className="text-sm text-slate-300">Maximum clip seconds
              <input type="number" min="5" max="300" value={targetMax} onChange={event => setTargetMax(Number(event.target.value))}
                className="mt-2 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2" /></label></div>
          <button disabled={busy || !rights || !source.trim() || targetMin > targetMax || targetMin < 5 || targetMax > 300} className="rounded-lg bg-orange-500 px-5 py-3 font-semibold text-slate-950 disabled:cursor-not-allowed disabled:opacity-40">Create capture job</button>
        </form><p className="mt-4 text-xs text-slate-500">Direct HTTPS HLS hosts must be listed in CLIPFORGE_SOURCE_HOSTS. Public YouTube video and live-page URLs are supported when capture rights are confirmed. Twitch page URLs are not yet supported.</p>
      </div>
      <div><div className="flex items-end justify-between gap-3"><div><h2 className="text-xl font-semibold">Jobs</h2><p className="mt-2 text-sm text-slate-400">Refreshes every three seconds.</p></div>
        <button onClick={refreshJobs} className="rounded-lg border border-slate-700 px-3 py-2 text-sm">Refresh</button></div>
        {jobs.length === 0 && <div className="mt-5 rounded-xl border border-dashed border-slate-700 p-8 text-center text-slate-400">No capture jobs yet.</div>}
        <div className="mt-5 space-y-4">{jobs.map(job => <article key={job.id} className="rounded-xl border border-slate-800 bg-slate-900 p-5">
          <div className="flex flex-wrap items-start justify-between gap-3"><div className="min-w-0"><p className="truncate font-medium" title={job.source_uri}>{job.source_uri}</p>
            <p className="mt-1 text-xs text-slate-500">{job.platform} · {job.id}</p></div><span className="rounded-full border border-slate-700 px-3 py-1 text-xs font-semibold">{job.state}</span></div>
          <div className="mt-4 flex flex-wrap gap-4 text-sm text-slate-300"><span>{job.segment_count} segments</span><span>Worker {job.worker_online ? 'online' : 'offline'}</span><span>{job.candidate_min_seconds}–{job.candidate_max_seconds}s clips</span><span>Auto render batch {job.auto_render_limit}</span><span>Best moments cap {job.auto_highlight_limit}</span><span>Source retention {job.source_retention_days} days</span>
            {job.capabilities.is_live !== undefined && <span>{job.capabilities.is_live ? 'Live' : 'Recording'}</span>}</div>
          {job.capabilities.duration_seconds && <p className="mt-2 text-sm text-slate-400">Captured through {formatTime(job.captured_end_seconds)} of {formatTime(job.capabilities.duration_seconds)} source time.</p>}
          {job.editorial_review && <p className="mt-2 text-sm text-slate-400">Story review: {job.editorial_review.state.toLowerCase().replaceAll('_', ' ')}{job.editorial_review.total_count ? ` · ${job.editorial_review.reviewed_count ?? 0}/${job.editorial_review.total_count} candidates` : ''}{job.editorial_review.reason ? ` (${job.editorial_review.reason})` : ''}</p>}
          {job.highlight_selection && <p className="mt-2 text-sm text-slate-400">Selected {job.highlight_selection.selected_candidate_ids.length} evidenced moments for automatic rendering{job.highlight_selection.reason ? ` · ${job.highlight_selection.reason.replaceAll('_', ' ')}` : ''}.</p>}
          {job.last_error && <p className="mt-4 rounded-lg bg-amber-950 p-3 text-sm text-amber-300">{job.last_error}</p>}
          <div className="mt-5 flex gap-2">
            <button onClick={() => inspect(job)} className="rounded-lg border border-orange-700 px-3 py-2 text-sm text-orange-300">Timeline</button>
            {!['FINALISING', 'COMPLETED', 'STOPPED', 'FAILED'].includes(job.state) && <button onClick={() => {
              setEditingSettingsId(editingSettingsId === job.id ? null : job.id)
              setSettingsMin(job.candidate_min_seconds)
              setSettingsMax(job.candidate_max_seconds)
              setSettingsRenderLimit(job.auto_render_limit)
              setSettingsHighlightLimit(job.auto_highlight_limit)
              setSettingsRetentionDays(job.source_retention_days)
            }} className="rounded-lg border border-slate-700 px-3 py-2 text-sm">Clip settings</button>}
            {['PROBING', 'WAITING_FOR_STREAM', 'CONNECTING', 'CAPTURING'].includes(job.state) && <button disabled={busy} onClick={() => command(job, 'pause')} className="rounded-lg border border-slate-700 px-3 py-2 text-sm">Pause</button>}
            {(job.state === 'PAUSED' || job.state === 'FAILED' && !job.failure_phase ||
              job.state === 'DRAINING' && !!job.capabilities.duration_seconds &&
              job.captured_end_seconds < job.capabilities.duration_seconds * 0.98) &&
              <button disabled={busy} onClick={() => command(job, 'resume')} className="rounded-lg border border-slate-700 px-3 py-2 text-sm">Resume capture</button>}
            {job.state === 'FAILED' && job.failure_phase && <button disabled={busy} onClick={() => retryProcessing(job)} className="rounded-lg border border-amber-700 px-3 py-2 text-sm text-amber-300">Retry processing</button>}
            {['CREATED', 'PROBING', 'WAITING_FOR_STREAM', 'CONNECTING', 'CAPTURING', 'PAUSED', 'RECOVERING'].includes(job.state) && <button disabled={busy} onClick={() => command(job, 'stop')} className="rounded-lg border border-red-900 px-3 py-2 text-sm text-red-300">Stop</button>}
            {job.state === 'COMPLETED' && <button disabled={busy} onClick={() => pruneSources(job, false)} className="rounded-lg border border-slate-700 px-3 py-2 text-sm">Preview source cleanup</button>}
          </div>
          {editingSettingsId === job.id && <form onSubmit={event => saveJobSettings(event, job)} className="mt-4 grid gap-3 rounded-lg border border-slate-700 p-4 sm:grid-cols-5">
            <label className="text-sm">Minimum seconds<input type="number" min="5" max="300" value={settingsMin} onChange={event => setSettingsMin(Number(event.target.value))} className="mt-1 w-full rounded border border-slate-700 bg-slate-950 px-3 py-2" /></label>
            <label className="text-sm">Maximum seconds<input type="number" min="5" max="300" value={settingsMax} onChange={event => setSettingsMax(Number(event.target.value))} className="mt-1 w-full rounded border border-slate-700 bg-slate-950 px-3 py-2" /></label>
            <label className="text-sm">Auto render batch size<input type="number" min="0" max="100" value={settingsRenderLimit} onChange={event => setSettingsRenderLimit(Number(event.target.value))} className="mt-1 w-full rounded border border-slate-700 bg-slate-950 px-3 py-2" /></label>
            <label className="text-sm">Best moments cap<input type="number" min="0" max="100" value={settingsHighlightLimit} onChange={event => setSettingsHighlightLimit(Number(event.target.value))} className="mt-1 w-full rounded border border-slate-700 bg-slate-950 px-3 py-2" /></label>
            <label className="text-sm">Source retention days<input type="number" min="1" max="3650" value={settingsRetentionDays} onChange={event => setSettingsRetentionDays(Number(event.target.value))} className="mt-1 w-full rounded border border-slate-700 bg-slate-950 px-3 py-2" /></label>
            <button disabled={busy || settingsMin < 5 || settingsMax > 300 || settingsMin > settingsMax || settingsRenderLimit < 0 || settingsRenderLimit > 100 || settingsHighlightLimit < 0 || settingsHighlightLimit > 100 || settingsRetentionDays < 1 || settingsRetentionDays > 3650} className="rounded border border-orange-700 px-3 py-2 text-sm text-orange-300 disabled:opacity-40">Save clip settings</button>
          </form>}
          {sourcePrune?.jobId === job.id && <div className="mt-4 rounded-lg border border-amber-900 p-4 text-sm">
            <p>{sourcePrune.result.removed ? `${sourcePrune.result.removed_count} indexed source files deleted.` : `${sourcePrune.result.file_count} indexed source files eligible (${(sourcePrune.result.bytes / 1e9).toFixed(2)} GB).`}</p>
            {sourcePrune.result.missing_count > 0 && <p className="mt-1 text-amber-300">{sourcePrune.result.missing_count} indexed files were already missing.</p>}
            {sourcePrune.result.limited && <p className="mt-1 text-slate-400">This batch is limited to 1,000 files. Preview again to inspect the next batch.</p>}
            {!sourcePrune.result.removed && sourcePrune.result.file_count > 0 && <><p className="mt-2 text-amber-300">Deleting original footage prevents new renders from those segments. Finished clips remain.</p>
              <label className="mt-3 flex items-start gap-2"><input type="checkbox" checked={sourceDeleteConfirmed} onChange={event => setSourceDeleteConfirmed(event.target.checked)} className="mt-1" />I understand and want to delete these original files.</label>
              <button disabled={busy || !sourceDeleteConfirmed} onClick={() => pruneSources(job, true)} className="mt-3 rounded border border-red-800 px-3 py-2 text-red-300 disabled:opacity-40">Delete eligible source files</button></>}
          </div>}
        </article>)}</div>
      </div>
    </section>
    {selected && <section className="mt-12 border-t border-slate-800 pt-8" aria-label="Event timeline">
      <div className="flex flex-wrap items-center justify-between gap-3"><div><h2 className="text-xl font-semibold">Event timeline</h2>
        <p className="mt-1 text-sm text-slate-400">{selected.source_uri}</p></div>
        <div className="flex gap-2"><button onClick={() => inspect(selected, search)} className="rounded-lg border border-slate-700 px-3 py-2 text-sm">Refresh timeline</button>
          <button disabled={busy} onClick={() => generate(selected)} className="rounded-lg border border-orange-700 px-3 py-2 text-sm text-orange-300 disabled:opacity-40">Generate candidates</button></div></div>
      <p className="mt-4 text-sm text-slate-400">Analysis: {analysisSummary?.completed ?? 0} of {analysisSummary?.total_segments ?? 0} segments complete · showing the latest {segments.length} segments</p>
      {segments.filter(item => item.analysis_state === 'FAILED').map(item => <p key={item.sequence} className="mt-2 text-sm text-amber-300">Segment {item.sequence}: {item.analysis_error}</p>)}
      <div className="mt-6 grid gap-8 lg:grid-cols-2">
        <div><h3 className="font-semibold">Measured events</h3><div className="mt-3 max-h-96 space-y-2 overflow-auto">
          {events.length === 0 && <p className="text-sm text-slate-500">No events recorded yet.</p>}
          {events.map((item, index) => <div key={`${item.start_seconds}-${index}`} className="rounded-lg border border-slate-800 p-3 text-sm">
            <span className="font-mono text-orange-300">{formatTime(item.start_seconds)}</span> <span className="ml-3">{item.category.replaceAll('_', ' ')}</span>
            {typeof item.evidence.text === 'string' && <p className="mt-1 text-slate-400">{item.evidence.text}</p>}</div>)}
        </div></div>
        <div><h3 className="font-semibold">Transcript</h3><form onSubmit={event => { event.preventDefault(); inspect(selected, search) }} className="mt-3 flex gap-2">
          <input value={search} onChange={event => setSearch(event.target.value)} placeholder="Search speech"
            className="min-w-0 flex-1 rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-sm" />
          <button className="rounded-lg border border-slate-700 px-3 py-2 text-sm">Search</button></form>
          <div className="mt-3 max-h-80 space-y-2 overflow-auto">{transcript.length === 0 && <p className="text-sm text-slate-500">No matching speech yet.</p>}
            {transcript.map((item, index) => <div key={`${item.start_seconds}-${index}`} className="rounded-lg border border-slate-800 p-3 text-sm">
              <span className="font-mono text-orange-300">{formatTime(item.start_seconds)}</span> <span className="ml-2">{item.text}</span></div>)}</div>
        </div>
      </div>
      <div className="mt-8"><h3 className="font-semibold">Clip candidates</h3><p className="mt-1 text-sm text-slate-400">Ranked from measured visual, speech and audio evidence. A candidate needs a visual signal and nearby audio or speech.</p>
        {candidates.length === 0 && <p className="mt-3 text-sm text-slate-500">No qualifying moments in fully analysed footage yet.</p>}
        <div className="mt-3 grid gap-3 md:grid-cols-2">{candidates.map(item => <article key={item.id} className="rounded-lg border border-slate-800 bg-slate-900 p-4">
          <div className="flex items-center justify-between gap-3"><span className="font-mono text-orange-300">{formatTime(item.start_seconds)}–{formatTime(item.end_seconds)}</span>
            <span className="rounded-full bg-orange-950 px-3 py-1 text-xs text-orange-200">{item.score?.toFixed(1) ?? '—'} / 100</span></div>
          <p className="mt-2 text-sm font-medium">{item.category.replaceAll('_', ' ')}</p>
          <p className="mt-1 text-xs text-slate-500">{item.status} · {item.evidence_event_ids.length} evidence events</p>
          {item.score_breakdown.highlight_selection && <p className="mt-1 text-xs text-amber-300">Story selection: {item.score_breakdown.highlight_selection.selected ? `selected #${item.score_breakdown.highlight_selection.rank}` : item.score_breakdown.highlight_selection.reason.replaceAll('_', ' ')}</p>}
          {item.score_breakdown.editorial_review?.state === 'COMPLETED' && <p className="mt-1 text-xs text-slate-400">Story review: {item.score_breakdown.editorial_review.summary}</p>}
          {item.score_breakdown.editorial_review?.key_line && <p className="mt-1 text-xs text-slate-300">Spoken line to verify: {item.score_breakdown.editorial_review.key_line}</p>}
          <ul className="mt-3 list-inside list-disc space-y-1 text-sm text-slate-300">{item.reasons.map(reason => <li key={reason}>{reason}</li>)}</ul>
          <details className="mt-3 text-xs text-slate-400"><summary className="cursor-pointer">Score details</summary>
            <div className="mt-2 flex flex-wrap gap-2">{Object.entries(item.score_breakdown.components ?? {}).map(([name, value]) =>
              <span key={name} className="rounded bg-slate-800 px-2 py-1">{name}: {value.toFixed(0)}</span>)}</div>
            {item.score_breakdown.penalties?.map(penalty => <p key={penalty.reason} className="mt-2 text-amber-300">{penalty.reason}: −{penalty.points}</p>)}</details>
          <button onClick={() => openProject(item)} className="mt-4 rounded border border-orange-700 px-3 py-2 text-sm text-orange-300">Open edit plan</button>
        </article>)}</div></div>
      {project && draftPlan && <div className="mt-10 rounded-xl border border-slate-700 bg-slate-900 p-6">
        <div className="flex items-start justify-between gap-4"><div><h3 className="font-semibold">{project.title}</h3>
          <p className="mt-1 text-sm text-slate-400">Edit plan v{project.versions.at(-1)?.version_number} · {project.versions.length} saved version{project.versions.length === 1 ? '' : 's'} · original footage is preserved</p></div>
          <button onClick={() => { setProject(null); setDraftPlan(null); setProjectTranscript([]) }} className="text-sm text-slate-400">Close</button></div>
        <p className="mt-4 text-sm text-slate-300">Source {formatTime(draftPlan.source_range.start)}–{formatTime(draftPlan.source_range.end)} · {draftPlan.canvas.width}×{draftPlan.canvas.height} at {draftPlan.canvas.fps} fps</p>
        <div className="mt-5 space-y-2">{draftPlan.video_segments.map((cut, index) => <div key={`${cut.start}-${index}`} className="flex flex-wrap items-center gap-3 rounded-lg border border-slate-700 p-3 text-sm">
          <span className="w-28 font-mono text-orange-300">{formatTime(cut.start)}–{formatTime(cut.end)}</span>
          <select value={cut.mode} onChange={event => setCutMode(index, event.target.value as LayoutMode)} className="rounded border border-slate-700 bg-slate-950 px-2 py-2"
            aria-label={`Layout for ${formatTime(cut.start)} to ${formatTime(cut.end)}`}>
            <option value="gameplay_full">Gameplay full</option>
            <option value="gameplay_with_facecam" disabled={!faceRegion}>Gameplay with facecam</option>
            <option value="vertical_split" disabled={!faceRegion}>Vertical split</option>
            <option value="facecam_reaction" disabled={!faceRegion}>Creator reaction</option>
            <option value="reaction_strip" disabled={!faceRegion}>Reaction strip</option>
            <option value="facecam_top" disabled={!faceRegion}>Pinned facecam at top</option>
          </select><span className="text-slate-400">{cut.reason}</span>
          {cut.mode === 'gameplay_full' && <div className="flex w-full flex-wrap items-center gap-3 text-xs text-slate-300">
            <label className="flex items-center gap-2"><input type="checkbox" checked={Boolean(cut.gameplay_focus)}
              onChange={event => setCutFocus(index, event.target.checked ? { start_x: 0.5, end_x: 0.5, safe_margin: 0.03 } : null)} />Portrait action crop</label>
            {cut.gameplay_focus && <><label>Start centre % <input type="number" min="0" max="100" step="1"
              value={Math.round(cut.gameplay_focus.start_x * 100)}
              onChange={event => setCutFocus(index, { ...cut.gameplay_focus!, start_x: Number(event.target.value) / 100 })}
              className="ml-1 w-16 rounded border border-slate-700 bg-slate-950 px-2 py-1" /></label>
              <label>End centre % <input type="number" min="0" max="100" step="1"
                value={Math.round(cut.gameplay_focus.end_x * 100)}
                onChange={event => setCutFocus(index, { ...cut.gameplay_focus!, end_x: Number(event.target.value) / 100 })}
                className="ml-1 w-16 rounded border border-slate-700 bg-slate-950 px-2 py-1" /></label>
              <label>Safe margin % <input type="number" min="0" max="15" step="1"
                value={Math.round((cut.gameplay_focus.safe_margin ?? 0.03) * 100)}
                onChange={event => setCutFocus(index, { ...cut.gameplay_focus!, safe_margin: Number(event.target.value) / 100 })}
                className="ml-1 w-16 rounded border border-slate-700 bg-slate-950 px-2 py-1" /></label></>}
          </div>}</div>)}</div>
        {draftPlan.video_segments.length > 1 && <div className="mt-5 space-y-2"><h4 className="text-sm font-medium">Transitions at layout cuts</h4>
          {draftPlan.video_segments.slice(0, -1).map(cut => {
            const transition = draftPlan.transitions.find(item => Math.abs(item.at - cut.end) < 0.002)
            return <div key={cut.end} className="flex flex-wrap items-center gap-3 text-sm"><span className="w-28 font-mono text-orange-300">{formatTime(cut.end)}</span>
              <select value={transition ? 'crossfade' : 'cut'} onChange={event => setDraftPlan({ ...draftPlan,
                transitions: event.target.value === 'crossfade'
                  ? [...draftPlan.transitions.filter(item => Math.abs(item.at - cut.end) >= 0.002), { kind: 'crossfade' as const, at: cut.end, duration: 0.2 }].sort((a, b) => a.at - b.at)
                  : draftPlan.transitions.filter(item => Math.abs(item.at - cut.end) >= 0.002) })}
                className="rounded border border-slate-700 bg-slate-950 px-2 py-2"><option value="cut">Cut</option><option value="crossfade">Crossfade</option></select>
              {transition && <label>Duration seconds <input type="number" min="0.1" max="0.5" step="0.05" value={transition.duration}
                onChange={event => setDraftPlan({ ...draftPlan, transitions: draftPlan.transitions.map(item => item === transition ? { ...item, duration: Number(event.target.value) } : item) })}
                className="ml-2 w-20 rounded border border-slate-700 bg-slate-950 px-2 py-2" /></label>}</div>
          })}</div>}
        <div className="mt-5 grid gap-4 sm:grid-cols-2"><label className="text-sm text-slate-300">Caption font size
          <input type="number" min="24" max="120" value={draftPlan.caption_style.font_size}
            onChange={event => setDraftPlan({ ...draftPlan, caption_style: { ...draftPlan.caption_style, font_size: Number(event.target.value) } })}
            className="mt-2 block w-full rounded border border-slate-700 bg-slate-950 px-3 py-2" /></label>
          <label className="text-sm text-slate-300">Caption lines
            <input type="number" min="1" max="3" value={draftPlan.caption_style.max_lines}
              onChange={event => setDraftPlan({ ...draftPlan, caption_style: { ...draftPlan.caption_style, max_lines: Number(event.target.value) } })}
              className="mt-2 block w-full rounded border border-slate-700 bg-slate-950 px-3 py-2" /></label>
          <label className="text-sm text-slate-300">Original audio gain (dB)
            <input type="number" min="-12" max="12" step="0.5" value={draftPlan.audio.gain_db}
              onChange={event => setDraftPlan({ ...draftPlan, audio: { ...draftPlan.audio, gain_db: Number(event.target.value) } })}
              className="mt-2 block w-full rounded border border-slate-700 bg-slate-950 px-3 py-2" /></label>
          <label className="flex items-center gap-2 text-sm text-slate-300"><input type="checkbox" checked={draftPlan.audio.normalise}
            onChange={event => setDraftPlan({ ...draftPlan, audio: { ...draftPlan.audio, normalise: event.target.checked } })} />Normalise original audio</label>
          <label className="text-sm text-slate-300">Revision note
            <input value={changeReason} onChange={event => setChangeReason(event.target.value)}
              className="mt-2 block w-full rounded border border-slate-700 bg-slate-950 px-3 py-2" /></label></div>
        {projectTranscript.length > 0 && <div className="mt-6"><h4 className="text-sm font-medium">Review caption wording</h4>
          <p className="mt-1 text-xs text-slate-400">Corrections are saved in this edit version. Low-confidence speech is omitted unless corrected here.</p>
          <div className="mt-3 max-h-80 space-y-3 overflow-auto">{projectTranscript.map(item => {
            const correction = draftPlan.caption_overrides.find(value => value.segment_id === item.id)
            return <label key={item.id} className="block rounded border border-slate-700 p-3 text-sm">
              <span className="font-mono text-orange-300">{formatTime(item.start_seconds)}–{formatTime(item.end_seconds)}</span>
              <span className="ml-3 text-xs text-slate-400">ASR confidence {item.confidence?.toFixed(2) ?? 'unknown'}{item.confidence !== null && item.confidence < 0.55 && !correction ? ' · omitted' : ''}</span>
              <textarea maxLength={500} value={correction?.text ?? item.text} onChange={event => setCaptionText(item.id, event.target.value)}
                className="mt-2 block w-full rounded border border-slate-700 bg-slate-950 px-3 py-2" rows={2} />
              {correction && <button type="button" onClick={() => setCaptionText(item.id, null)} className="mt-2 text-xs text-slate-400">Reset to automatic caption</button>}
            </label>
          })}</div></div>}
        <div className="mt-5 flex flex-wrap gap-3"><button disabled={busy || changeReason.trim().length < 3 || draftPlan.caption_overrides.some(item => !item.text.trim())} onClick={saveEdit} className="rounded bg-orange-500 px-4 py-2 text-sm font-semibold text-slate-950 disabled:opacity-40">Save new version</button>
          <button disabled={busy} onClick={queueRender} className="rounded border border-orange-700 px-4 py-2 text-sm text-orange-300 disabled:opacity-40">Render latest version</button></div>
        <p className="mt-3 text-xs text-slate-500">The render worker runs in its own terminal. Quality checks can mark a rendered output as failed.</p>
        {renders.length > 0 && <div className="mt-6 space-y-4"><h4 className="font-medium">Renders and quality</h4>
          {renders.map(item => <div key={item.id} className="rounded-lg border border-slate-700 p-4 text-sm">
            <p>Version {item.version_number} · <span className={item.state === 'COMPLETED' ? 'text-emerald-300' : item.state.startsWith('FAILED') ? 'text-red-300' : 'text-amber-300'}>{item.state}</span>
              {item.quality_results?.technical_score !== undefined && <span className="ml-3 text-slate-400">Technical score {item.quality_results.technical_score}</span>}
              {item.quality_results?.visual_score != null && <span className="ml-3 text-slate-400">Framing checks {item.quality_results.visual_score}</span>}
              {item.quality_results?.editorial_score != null && <span className="ml-3 text-slate-400">Pacing checks {item.quality_results.editorial_score}</span>}</p>
            {item.quality_results?.human_review_required && <p className="mt-1 text-xs text-slate-500">Scores cover measured checks. Review the full clip for story, reaction timing, and caption accuracy.</p>}
            {item.error && <p className="mt-2 text-red-300">{item.error}</p>}
            {item.quality_results?.warnings?.map(warning => <p key={warning} className="mt-1 text-amber-300">{warning}</p>)}
            {item.asset_id && <video controls preload="metadata" src={`/api/renders/${item.id}/video`} className="mt-4 max-h-[32rem] w-full rounded bg-black" />}
            {item.state === 'COMPLETED' && item.quality_passed && <div className="mt-4">
              <button type="button" onClick={() => setMetadataTarget(metadataTarget === item.id ? null : item.id)} className="rounded border border-cyan-800 px-3 py-2 text-cyan-300">{metadataTarget === item.id ? 'Close title drafts' : 'Create smart title & description'}</button>
              {metadataTarget === item.id && <div className="mt-3 space-y-3 rounded border border-slate-700 p-4">
                <p className="text-slate-400">The local vision model reviews three clip frames and reliable transcript. Drafts need your review before upload.</p>
                <label className="block">Game name, if known<input maxLength={80} value={metadataGameName} onChange={event => setMetadataGameName(event.target.value)} className="mt-1 w-full rounded border border-slate-700 bg-slate-950 px-3 py-2" /></label>
                <label className="block">Creator note, optional<textarea maxLength={500} value={metadataCreatorNote} onChange={event => setMetadataCreatorNote(event.target.value)} rows={2} className="mt-1 w-full rounded border border-slate-700 bg-slate-950 px-3 py-2" /></label>
                <button type="button" disabled={busy} onClick={() => generatePackaging(item.id)} className="rounded bg-cyan-700 px-3 py-2 font-medium disabled:opacity-40">Generate or load saved draft</button>
                {packagingJobs[item.id] && <p className="text-slate-400">Draft: {packagingJobs[item.id].state}</p>}
                {packagingJobs[item.id]?.error && <p className="text-red-300">{packagingJobs[item.id].error}</p>}
                {packagingJobs[item.id]?.result && <div className="space-y-3"><p>Observed: {packagingJobs[item.id]!.result!.draft.observed_event} · confidence {packagingJobs[item.id]!.result!.draft.confidence.toFixed(2)} · {packagingJobs[item.id]!.result!.method.replaceAll('_', ' ')}</p>
                  {packagingJobs[item.id]!.result!.draft.visual_evidence.map((evidence, at) => <p key={at} className="text-xs text-slate-400">{evidence}</p>)}
                  <div className="space-y-2">{packagingJobs[item.id]!.result!.draft.titles.map((title, at) => <button key={at} type="button" onClick={() => { const draft = packagingJobs[item.id]!.result!.draft; setPublishTitle(title); setPublishDescription(draft.description); setPublishTags(draft.tags.join(', ')); setPublishTarget(item.id); setPublishApproval(false) }} className="block w-full rounded border border-slate-600 px-3 py-2 text-left text-orange-300">Use: {title}</button>)}</div>
                  <p className="whitespace-pre-wrap text-slate-300">{packagingJobs[item.id]!.result!.draft.description}</p>
                  {packagingJobs[item.id]!.result!.warnings.map((warning, at) => <p key={at} className="text-xs text-amber-300">{warning}</p>)}
                </div>}
              </div>}
            </div>}
            {item.state === 'COMPLETED' && item.quality_passed && youtube?.connected && <div className="mt-4">
              <button onClick={() => { setPublishTarget(publishTarget === item.id ? null : item.id); setPublishApproval(false); setPublishAdditionalVersion(false) }} className="rounded border border-orange-700 px-3 py-2 text-orange-300">{publishTarget === item.id ? 'Close upload form' : 'Publish to YouTube'}</button>
              {publishTarget === item.id && <form onSubmit={event => queuePublish(event, item.id)} className="mt-4 space-y-3 rounded border border-slate-700 p-4">
                <label className="block">Title<input required maxLength={100} value={publishTitle} onChange={event => setPublishTitle(event.target.value)} className="mt-1 w-full rounded border border-slate-700 bg-slate-950 px-3 py-2" /></label>
                <label className="block">Description<textarea maxLength={5000} value={publishDescription} onChange={event => setPublishDescription(event.target.value)} className="mt-1 w-full rounded border border-slate-700 bg-slate-950 px-3 py-2" /></label>
                <label className="block">Tags, comma separated<input value={publishTags} onChange={event => setPublishTags(event.target.value)} className="mt-1 w-full rounded border border-slate-700 bg-slate-950 px-3 py-2" /></label>
                <label className="block">Visibility<select value={publishPrivacy} onChange={event => setPublishPrivacy(event.target.value as 'private' | 'unlisted' | 'public')} className="mt-1 block rounded border border-slate-700 bg-slate-950 px-3 py-2">
                  <option value="private">Private</option><option value="unlisted" disabled={youtube.policy === 'PRIVATE_ONLY'}>Unlisted</option><option value="public" disabled={youtube.policy === 'PRIVATE_ONLY' || youtube.policy === 'AUTO_UNLISTED'}>Public</option></select></label>
                <label className="flex items-start gap-2"><input type="checkbox" checked={publishApproval} onChange={event => setPublishApproval(event.target.checked)} className="mt-1" />I approve uploading this rendered video to the connected channel.</label>
                <label className="flex items-start gap-2 text-amber-300"><input type="checkbox" checked={publishAdditionalVersion} onChange={event => setPublishAdditionalVersion(event.target.checked)} className="mt-1" />Allow another version of this clip to be uploaded if an earlier version already exists.</label>
                <button disabled={busy || !publishApproval || !publishTitle.trim()} className="rounded bg-orange-500 px-4 py-2 font-semibold text-slate-950 disabled:opacity-40">Queue upload</button>
              </form>}</div>}
          </div>)}</div>}
      </div>}
      {layout && <div className="mt-10 border-t border-slate-800 pt-8"><h3 className="font-semibold">Source layout calibration</h3>
        <p className="mt-1 text-sm text-slate-400">Regions are fractions of the original frame, from 0 to 1. Confirm the facecam and mark areas such as the minimap to protect later during editing.</p>
        <div className="mt-5 grid gap-6 lg:grid-cols-[1.5fr_1fr]">
          <div className="relative overflow-hidden rounded-lg border border-slate-700 bg-slate-900">
            {layout.sample_available ? <img src={`/api/jobs/${selected.id}/layout-sample`} alt="Sample frame from captured stream" className="w-full" />
              : <div className="flex aspect-video items-center justify-center text-sm text-slate-500">Sample frame appears after the first segment is analysed.</div>}
            {faceRegion && <div className="pointer-events-none absolute border-2 border-orange-400 bg-orange-400/10" style={{ left: `${faceRegion.x * 100}%`, top: `${faceRegion.y * 100}%`, width: `${faceRegion.width * 100}%`, height: `${faceRegion.height * 100}%` }} />}
            {protectedRegions.map((region, index) => <div key={index} className="pointer-events-none absolute border-2 border-cyan-400 bg-cyan-400/10" style={{ left: `${region.x * 100}%`, top: `${region.y * 100}%`, width: `${region.width * 100}%`, height: `${region.height * 100}%` }} />)}
          </div>
          <div><p className="text-sm text-slate-400">{layout.user_confirmed ? 'Manually confirmed' : layout.facecam_region ? `Facecam proposed · confidence ${layout.confidence?.toFixed(2) ?? 'unknown'}` : 'No facecam detected'}</p>
            <div className="mt-3 flex gap-2"><button onClick={() => setFaceRegion({ x: 0.75, y: 0.05, width: 0.2, height: 0.25 })} className="rounded border border-slate-700 px-3 py-2 text-xs">Set facecam region</button>
              <button onClick={() => setFaceRegion(null)} className="rounded border border-slate-700 px-3 py-2 text-xs">No facecam</button></div>
            {faceRegion && <RegionFields label="Facecam" region={faceRegion} onChange={setFaceRegion} />}
            <label className="mt-5 block text-sm">Creator layout<select value={facecamLayout} onChange={event => setFacecamLayout(event.target.value as 'adaptive' | 'top')} className="mt-1 block rounded border border-slate-700 bg-slate-950 px-3 py-2">
              <option value="adaptive">Adaptive (show during reactions)</option><option value="top">Pinned facecam at top (CarryMinati template)</option>
            </select></label>
            <div className="mt-5 flex items-center justify-between"><h4 className="text-sm font-medium">Protected HUD areas</h4>
              <button onClick={() => setProtectedRegions([...protectedRegions, { x: 0, y: 0.75, width: 0.2, height: 0.2 }])} className="text-xs text-cyan-300">Add area</button></div>
            {protectedRegions.map((region, index) => <div key={index} className="mt-3"><RegionFields label={`Area ${index + 1}`} region={region}
              onChange={value => setProtectedRegions(protectedRegions.map((item, at) => at === index ? value : item))} />
              <button onClick={() => setProtectedRegions(protectedRegions.filter((_, at) => at !== index))} className="mt-1 text-xs text-red-300">Remove area</button></div>)}
            <button disabled={busy} onClick={() => saveLayout(selected)} className="mt-5 rounded-lg bg-orange-500 px-4 py-2 text-sm font-semibold text-slate-950 disabled:opacity-40">Save calibration</button>
          </div>
        </div></div>}
    </section>}
    <section className="mt-14 border-t border-slate-800 pt-8"><h2 className="text-lg font-semibold">Build status</h2>
      <div className="mt-4 flex flex-wrap gap-2">{capabilities?.available.map(item => <span key={item} className="rounded-full bg-emerald-950 px-3 py-1 text-xs text-emerald-300">{item}</span>)}</div>
      <p className="mt-4 text-sm text-slate-500">Next: {capabilities?.planned.join(' · ')}</p></section>
  </div></main>
}

function StatusCard({ label, value, detail }: { label: string; value: string; detail: string }) {
  return <div className="rounded-xl border border-slate-800 bg-slate-900 p-6"><p className="text-xs font-semibold uppercase tracking-widest text-slate-500">{label}</p>
    <p className="mt-3 text-2xl font-semibold">{value}</p><p className="mt-2 text-sm text-slate-400">{detail}</p></div>
}

function RegionFields({ label, region, onChange }: { label: string; region: Region; onChange: (value: Region) => void }) {
  return <fieldset className="mt-3 grid grid-cols-4 gap-2"><legend className="mb-2 text-xs text-slate-400">{label}</legend>
    {(['x', 'y', 'width', 'height'] as const).map(key => <label key={key} className="text-xs text-slate-400">{key}
      <input type="number" min="0" max="1" step="0.01" value={region[key]} onChange={event => onChange({ ...region, [key]: Number(event.target.value) })}
        className="mt-1 w-full rounded border border-slate-700 bg-slate-950 px-2 py-2 text-slate-100" /></label>)}
  </fieldset>
}

function formatTime(seconds: number): string {
  const whole = Math.floor(seconds)
  return `${String(Math.floor(whole / 60)).padStart(2, '0')}:${String(whole % 60).padStart(2, '0')}`
}

function toLocalInput(utcIso: string): string {
  const time = new Date(utcIso)
  return new Date(time.getTime() - time.getTimezoneOffset() * 60000).toISOString().slice(0, 16)
}
