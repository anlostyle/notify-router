import { DELIVERY_BATCH_SIZE } from './constants.js'

export const state = {
  session: null,
  status: null,
  config: null,
  appearance: {
    appearance_background: '', appearance_background_url: '', appearance_backgrounds: [],
    appearance_glass_opacity: 50, appearance_glass_brightness: 45,
    appearance_glass_blur: 10, appearance_mask_opacity: 50,
  },
  templates: [],
  eventTypes: [],
  plugins: [],
  pluginStore: { sources: [], plugins: [] },
  pluginStoreLoading: false,
  pluginStoreError: '',
  pluginStoreRequest: 0,
  monitors: { items: [], events: [], summary: {} },
  tasks: { items: [], runs: [], summary: {} },
  deliveries: [],
  deliveryVisible: DELIVERY_BATCH_SIZE,
  logs: [],
  query: '',
  deliveryStatus: '',
  deliveryFilters: { route_id: '', channel_name: '', error: '', date_from: '', date_to: '' },
  deliveryFiltersOpen: null,
  health: null,
  healthTimer: null,
  lastPage: '',
  modalSubmit: null,
  modalReturnFocus: null,
  modalRevision: 0,
  logTimer: null,
  pluginLogTimer: null,
}

export function matches(...values) {
  const query = state.query.trim().toLowerCase()
  return !query || values.some(value => String(value ?? '').toLowerCase().includes(query))
}
