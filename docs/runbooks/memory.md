# Runbook: ShopServiceMemoryGrowth

**Meaning:** resident memory grew more than 20 MB in 10 minutes and has not plateaued.

1. Compare memory with traffic on the overview dashboard. Growth that tracks request count suggests per-request state.
2. Check in-process caches (`shop_recommendation_cache_entries`). A healthy bounded cache flattens at its max size.
3. Look at the last deploy's diff for caches, global collections or listeners that are never cleaned up.
4. Short term: restart the pods. Long term: bound the structure.
