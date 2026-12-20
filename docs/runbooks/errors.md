# Runbook: ShopServiceHighErrorRate

**Meaning:** more than 2% of shop-service requests return 5xx over 5 minutes.

1. Open the *shop-service overview* dashboard. Which routes and status codes? Did it start at a deploy marker?
2. Error logs: `{service="shop-service"} | json | level="error"`. Group by `exc_type`.
3. If it started with a deploy and the stack trace points into the new change, roll back or fix forward.
4. 502s with "payment gateway" messages: check the gateway's status and `PAYMENT_TIMEOUT_SECONDS`.

Vigil handles this alert automatically and posts its diagnosis in the incident channel.
