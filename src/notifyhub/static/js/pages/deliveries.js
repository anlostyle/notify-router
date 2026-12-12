import { enterDeliveries, renderDeliveries, deliveryActions } from '../legacy_pages.js'

export default {
  onEnter: enterDeliveries,
  render: renderDeliveries,
  actions: deliveryActions,
}
