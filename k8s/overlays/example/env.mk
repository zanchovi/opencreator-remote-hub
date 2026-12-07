# Makefile settings for this overlay (included from $(K8S_OVERLAY)/env.mk).
# In your copy at k8s/overlays/local/ this file is git-ignored with the rest
# of the overlay. Use ?= so the environment still wins.

# kubeconfig for the target cluster. Empty: kubectl's default.
K8S_KUBECONFIG ?= $(KUBECONFIG)
# The registry repository `make k8s-build-push` pushes to; the same as
# newName in site/kustomization.yaml.
K8S_IMAGE      ?= registry.example.com/opencreator-remote-hub
# https://<hub-site HOST>: the EMQX JWT iss written into ./emqx.conf.
K8S_SITE_URL   ?= https://hub.example.com
