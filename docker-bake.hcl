# docker-bake.hcl - Multi-service Docker builds
# Usage: docker buildx bake -f docker-bake.hcl [target]
# Or: docker buildx bake -f docker-bake.hcl --push
#
# Note: cache configuration is handled by the workflow invoking bake

variable "REGISTRY" {
  default = "267685730035.dkr.ecr.us-east-1.amazonaws.com/nous"
}

variable "TAG" {
  default = "latest"
}

variable "PYTHON_VERSION" {
  default = "3.11"
}

variable "NODE_VERSION" {
  default = "24"
}

variable "BACKEND_URL" {
  default = ""
}

variable "NEXT_PUBLIC_SUPABASE_URL" {
  default = ""
}

variable "NEXT_PUBLIC_SUPABASE_ANON_KEY" {
  default = ""
}

# Default group - builds all production services
group "default" {
  targets = ["backend", "frontend"]
}

# All services. The Celery worker and beat run the backend image
# (backend/docker/Dockerfile.prod) with a different command.
group "all" {
  targets = ["backend", "frontend"]
}

# Core services only
group "core" {
  targets = ["backend", "frontend"]
}

# Backend API service
target "backend" {
  dockerfile = "backend/docker/Dockerfile.prod"
  context    = "."
  platforms  = ["linux/amd64", "linux/arm64"]
  tags = [
    "${REGISTRY}/backend:${TAG}",
    "${REGISTRY}/backend:latest"
  ]
  args = {
    PYTHON_VERSION = "${PYTHON_VERSION}"
  }
}

# Frontend Next.js service
target "frontend" {
  dockerfile = "frontend/Dockerfile.prod"
  context    = "."
  platforms  = ["linux/amd64", "linux/arm64"]
  tags = [
    "${REGISTRY}/frontend:${TAG}",
    "${REGISTRY}/frontend:latest"
  ]
  args = {
    NODE_VERSION = "${NODE_VERSION}"
    BACKEND_URL = "${BACKEND_URL}"
    NEXT_PUBLIC_SUPABASE_URL = "${NEXT_PUBLIC_SUPABASE_URL}"
    NEXT_PUBLIC_SUPABASE_ANON_KEY = "${NEXT_PUBLIC_SUPABASE_ANON_KEY}"
  }
}

# Development build (single platform, no push). Inherits the backend target's
# backend/docker/Dockerfile.prod.
target "backend-dev" {
  inherits   = ["backend"]
  platforms  = ["linux/amd64"]
  tags       = ["rag-backend:dev"]
  output     = ["type=docker"]
}

target "frontend-dev" {
  inherits   = ["frontend"]
  platforms  = ["linux/amd64"]
  dockerfile = "frontend/Dockerfile"
  target     = "development"
  tags       = ["rag-frontend:dev"]
  output     = ["type=docker"]
}

# Lint tools only (minimal image for CI)
# Build: docker buildx bake -f docker-bake.hcl lint
# Usage: docker run --rm rag-lint:latest ruff check backend/src
target "lint" {
  dockerfile = "backend/docker/Dockerfile.lint"
  context    = "."
  platforms  = ["linux/amd64"]
  tags       = ["rag-lint:latest"]
  output     = ["type=docker"]
  args = {
    PYTHON_VERSION = "${PYTHON_VERSION}"
  }
}
