# SPDX-FileCopyrightText: 2026 Greenbone AG
#
# SPDX-License-Identifier: AGPL-3.0-only

CHART_DIR := charts/gvm-lite-stack
PODMAN_CHART := charts/gvm-lite-podman

.PHONY: fmt fmt-check lint test render validate check cover

fmt:
	@command -v yamlfmt >/dev/null 2>&1 || (echo "yamlfmt not installed" && exit 1)
	yamlfmt -match_type doublestar \
	  "charts/**/Chart.yaml" \
	  "charts/**/values.yaml" \
	  "charts/**/values-*.yaml" \
	  "charts/**/tests/**/*.y*ml"

fmt-check:
	@command -v yamlfmt >/dev/null 2>&1 || (echo "yamlfmt not installed" && exit 1)
	yamlfmt -lint -match_type doublestar \
	  "charts/**/Chart.yaml" \
	  "charts/**/values.yaml" \
	  "charts/**/values-*.yaml" \
	  "charts/**/tests/**/*.y*ml"

lint:
	helm lint $(CHART_DIR) $(PODMAN_CHART)

test:
	helm unittest $(CHART_DIR) $(PODMAN_CHART)
	python3 scripts/test-podman-chart.py

render:
	helm template $(CHART_DIR) > /tmp/gvm-lite-stack.rendered.yaml

validate:
	@command -v kubeconform >/dev/null 2>&1 || (echo "kubeconform not installed" && exit 1)
	helm template $(CHART_DIR) | kubeconform -strict -ignore-missing-schemas
	helm template lite $(PODMAN_CHART) | kubeconform -strict

check: fmt-check lint test validate

cover:
	./scripts/helm_test_coverage.sh $(CHART_DIR)
