<template>
  <div class="restocking">
    <div class="page-header">
      <h2>{{ t('restocking.title') }}</h2>
      <p>{{ t('restocking.description') }}</p>
    </div>

    <div v-if="loading" class="loading">{{ t('common.loading') }}</div>
    <div v-else-if="initialError" class="error">{{ initialError }}</div>
    <div v-else>
      <div v-if="error" class="error">{{ error }}</div>

      <div v-if="placedOrder" class="success-banner">
        <div>
          <strong>{{ t('restocking.success.title') }}</strong>
          <p>
            {{ t('restocking.success.message', {
              id: placedOrder.id,
              date: formatOrderDate(placedOrder.expected_delivery)
            }) }}
          </p>
        </div>
        <router-link to="/orders">{{ t('restocking.success.viewOrders') }}</router-link>
      </div>

      <div class="card">
        <div class="card-header">
          <h3 class="card-title">{{ t('restocking.budget.title') }}</h3>
          <span class="budget-value">{{ formatMoney(budget) }}</span>
        </div>
        <input
          class="budget-slider"
          type="range"
          min="0"
          :max="maxBudget"
          step="50"
          :value="budget"
          :aria-label="t('restocking.budget.label')"
          @input="onBudgetInput"
        />
        <div class="budget-scale">
          <span>{{ formatMoney(0) }}</span>
          <span>{{ t('restocking.budget.max', { amount: formatMoney(maxBudget) }) }}</span>
        </div>
      </div>

      <div class="stats-grid">
        <div class="stat-card info">
          <div class="stat-label">{{ t('restocking.summary.selectedItems') }}</div>
          <div class="stat-value">{{ selectedItems.length }}</div>
        </div>
        <div class="stat-card success">
          <div class="stat-label">{{ t('restocking.summary.selectedTotal') }}</div>
          <div class="stat-value">{{ formatMoney(selectedTotal) }}</div>
          <div class="stat-sub">{{ t('restocking.summary.ofBudget', { budget: formatMoney(budget) }) }}</div>
        </div>
        <div class="stat-card warning">
          <div class="stat-label">{{ t('restocking.summary.longestLeadTime') }}</div>
          <div class="stat-value">{{ t('restocking.days', { count: longestLeadTime }) }}</div>
        </div>
      </div>

      <div class="card">
        <div class="card-header">
          <h3 class="card-title">{{ t('restocking.recommendations') }} ({{ recommendations.length }})</h3>
          <button
            class="place-order-btn"
            type="button"
            :disabled="!canPlaceOrder"
            @click="placeOrder"
          >
            {{ submitting ? t('restocking.placing') : t('restocking.placeOrder') }}
          </button>
        </div>

        <div v-if="recommendations.length === 0" class="empty-state">
          {{ t('restocking.empty') }}
        </div>
        <div v-else class="table-container" :class="{ refreshing }">
          <table>
            <thead>
              <tr>
                <th class="col-check">{{ t('restocking.table.select') }}</th>
                <th>{{ t('restocking.table.item') }}</th>
                <th>{{ t('restocking.table.trend') }}</th>
                <th>{{ t('restocking.table.shortfall') }}</th>
                <th>{{ t('restocking.table.quantity') }}</th>
                <th>{{ t('restocking.table.unitCost') }}</th>
                <th>{{ t('restocking.table.lineTotal') }}</th>
                <th>{{ t('restocking.table.leadTime') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="rec in recommendations" :key="rec.sku">
                <td class="col-check">
                  <input
                    type="checkbox"
                    :checked="selectedSkus.has(rec.sku)"
                    :aria-label="rec.name"
                    @change="toggleSelected(rec.sku)"
                  />
                </td>
                <td>
                  <strong>{{ translateProductName(rec.name) }}</strong>
                  <div class="sku">{{ rec.sku }}</div>
                </td>
                <td>
                  <span :class="['badge', getTrendClass(rec.trend)]">
                    {{ t(`trends.${rec.trend}`) }}
                  </span>
                </td>
                <td>{{ rec.shortfall }}</td>
                <td><strong>{{ rec.quantity }}</strong></td>
                <td>{{ formatMoney(rec.unit_cost) }}</td>
                <td><strong>{{ formatMoney(rec.line_total) }}</strong></td>
                <td>{{ t('restocking.days', { count: rec.lead_time_days }) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p class="note">{{ t('restocking.summary.note') }}</p>
      </div>
    </div>
  </div>
</template>

<script>
import { ref, computed, onMounted, onBeforeUnmount } from 'vue'
import { api } from '../api'
import { useI18n } from '../composables/useI18n'
import { formatCurrencyWithDecimals } from '../utils/currency'

const SLIDER_STEP = 50
const DEBOUNCE_MS = 250

export default {
  name: 'Restocking',
  setup() {
    // Note: global FilterBar filters intentionally do not apply to this page.
    const { t, currentLocale, currentCurrency, translateProductName } = useI18n()

    const loading = ref(true) // first load only; keeps the slider mounted afterwards
    const refreshing = ref(false)
    const initialError = ref(null)
    const error = ref(null)

    const budget = ref(0)
    const maxBudget = ref(0)
    const recommendations = ref([])
    // SKUs currently checked. Replaced (not mutated) so Vue tracks the change.
    const selectedSkus = ref(new Set())

    const submitting = ref(false)
    const placedOrder = ref(null)
    // True from the moment the slider moves until recommendations for that exact
    // budget arrive. Stays true if the refetch fails, so an order can never be
    // built from a list computed for a different budget.
    const stale = ref(false)

    let debounceTimer = null
    // Incremented per request so a slow older response cannot overwrite a newer one
    let requestId = 0

    const fetchRecommendations = async (amount) => {
      const myId = ++requestId
      refreshing.value = true
      try {
        const data = await api.getRestockRecommendations(amount)
        if (myId !== requestId) return null
        recommendations.value = data.recommendations
        stale.value = false
        // Reset to all checked after every refetch
        selectedSkus.value = new Set(data.recommendations.map(r => r.sku))
        return data
      } catch (err) {
        // A superseded request's failure is irrelevant: a newer one owns the UI.
        if (myId !== requestId) return null
        throw err
      } finally {
        if (myId === requestId) refreshing.value = false
      }
    }

    const loadInitial = async () => {
      try {
        loading.value = true
        initialError.value = null
        // Budget 0 is only used to discover max_budget
        const probe = await fetchRecommendations(0)
        if (!probe) return
        maxBudget.value = probe.max_budget
        // Default to about half of max, rounded to the slider step
        budget.value = Math.min(
          Math.round(probe.max_budget / 2 / SLIDER_STEP) * SLIDER_STEP,
          probe.max_budget
        )
        await fetchRecommendations(budget.value)
      } catch (err) {
        initialError.value = t('restocking.failed', { message: err.message })
        console.error('Restocking load error:', err)
      } finally {
        loading.value = false
      }
    }

    const onBudgetInput = (event) => {
      let value = Number(event.target.value)
      // A step of 50 can never land on max_budget itself (e.g. 4006.48), so
      // snap the top step to the exact max so the full shortfall can be covered.
      if (value >= Math.floor(maxBudget.value / SLIDER_STEP) * SLIDER_STEP) {
        value = maxBudget.value
      }
      budget.value = value
      placedOrder.value = null
      stale.value = true

      clearTimeout(debounceTimer)
      debounceTimer = setTimeout(async () => {
        try {
          error.value = null
          await fetchRecommendations(budget.value)
        } catch (err) {
          error.value = t('restocking.failed', { message: err.message })
          console.error('Restocking refetch error:', err)
        }
      }, DEBOUNCE_MS)
    }

    const toggleSelected = (sku) => {
      const next = new Set(selectedSkus.value)
      if (next.has(sku)) next.delete(sku)
      else next.add(sku)
      selectedSkus.value = next
      // A changed selection is a new order, so allow placing it.
      placedOrder.value = null
    }

    const selectedItems = computed(() =>
      recommendations.value.filter(r => selectedSkus.value.has(r.sku))
    )

    // Unchecking only removes an item; the freed budget is NOT reallocated to
    // other items, so the total can only go down from the server's selection.
    const selectedTotal = computed(() =>
      selectedItems.value.reduce((sum, r) => sum + r.line_total, 0)
    )

    // The order arrives when its slowest selected item arrives
    const longestLeadTime = computed(() =>
      selectedItems.value.reduce((max, r) => Math.max(max, r.lead_time_days), 0)
    )

    // After a successful order the button stays disabled until the budget or the
    // selection changes, so a second click can't submit the same order twice.
    const canPlaceOrder = computed(() =>
      selectedItems.value.length > 0 && !submitting.value && !stale.value && !placedOrder.value
    )

    const placeOrder = async () => {
      if (!canPlaceOrder.value) return
      try {
        submitting.value = true
        error.value = null
        placedOrder.value = null
        placedOrder.value = await api.createRestockOrder({
          budget: budget.value,
          items: selectedItems.value.map(r => ({ sku: r.sku, quantity: r.quantity }))
        })
      } catch (err) {
        const detail = err.response?.data?.detail
        error.value = t('restocking.orderFailed', {
          message: typeof detail === 'string' ? detail : (detail ? JSON.stringify(detail) : err.message)
        })
        console.error('Place order error:', err)
      } finally {
        submitting.value = false
      }
    }

    const getTrendClass = (trend) => {
      const map = { increasing: 'success', stable: 'info', decreasing: 'warning' }
      return map[trend] || 'info'
    }

    // Amounts are USD; converted to JPY in Japanese. Keep cents for USD.
    const formatMoney = (amount) => formatCurrencyWithDecimals(amount, currentCurrency.value, 2)

    const formatOrderDate = (dateString) => {
      const date = new Date(dateString)
      if (!dateString || isNaN(date.getTime())) return '-'
      const locale = currentLocale.value === 'ja' ? 'ja-JP' : 'en-US'
      return date.toLocaleDateString(locale, { year: 'numeric', month: 'short', day: 'numeric' })
    }

    onMounted(loadInitial)

    onBeforeUnmount(() => {
      clearTimeout(debounceTimer)
    })

    return {
      t,
      canPlaceOrder,
      loading,
      refreshing,
      initialError,
      error,
      budget,
      maxBudget,
      recommendations,
      selectedSkus,
      selectedItems,
      selectedTotal,
      longestLeadTime,
      submitting,
      placedOrder,
      onBudgetInput,
      toggleSelected,
      placeOrder,
      getTrendClass,
      formatMoney,
      formatOrderDate,
      translateProductName
    }
  }
}
</script>

<style scoped>
.budget-value {
  font-size: 1.5rem;
  font-weight: 700;
  color: #0f172a;
}

.budget-slider {
  width: 100%;
  accent-color: #2563eb;
  cursor: pointer;
}

.budget-scale {
  display: flex;
  justify-content: space-between;
  margin-top: 0.5rem;
  font-size: 0.813rem;
  color: #64748b;
}

.stat-sub {
  margin-top: 0.375rem;
  font-size: 0.813rem;
  color: #64748b;
}

.col-check {
  width: 70px;
}

.sku {
  font-size: 0.75rem;
  color: #64748b;
}

.refreshing {
  opacity: 0.6;
  transition: opacity 0.15s;
}

.empty-state {
  padding: 2rem;
  text-align: center;
  color: #64748b;
  font-size: 0.938rem;
}

.note {
  margin-top: 0.75rem;
  font-size: 0.813rem;
  color: #64748b;
}

.place-order-btn {
  padding: 0.5rem 1.25rem;
  background: #2563eb;
  color: white;
  border: none;
  border-radius: 6px;
  font-size: 0.875rem;
  font-weight: 600;
  cursor: pointer;
  transition: background 0.2s;
}

.place-order-btn:hover:not(:disabled) {
  background: #1d4ed8;
}

.place-order-btn:disabled {
  background: #cbd5e1;
  cursor: not-allowed;
}

.success-banner {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 1rem;
  background: #d1fae5;
  border: 1px solid #a7f3d0;
  color: #065f46;
  padding: 1rem;
  border-radius: 8px;
  margin-bottom: 1.25rem;
  font-size: 0.938rem;
}

.success-banner a {
  color: #065f46;
  font-weight: 600;
}
</style>
