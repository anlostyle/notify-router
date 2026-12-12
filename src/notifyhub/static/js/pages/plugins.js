import { enterPlugins, renderPlugins, pluginActions } from '../legacy_pages.js'

export default {
  onEnter: enterPlugins,
  render: renderPlugins,
  actions: pluginActions,
}
