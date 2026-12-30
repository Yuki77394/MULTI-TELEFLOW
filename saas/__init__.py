"""TeleFlow SaaS control layer (tenants, auth, subscriptions, onboarding).

This package wraps the existing forwarding engine with a multi-tenant control
plane. It never touches the engine's hot path except through the documented
hooks (RouteConfig tenant scope, stats failure counters). When the SaaS layer
is not bootstrapped (legacy mode) every guard degrades to the original
single-tenant behaviour.
"""
