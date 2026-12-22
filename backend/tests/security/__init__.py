"""
Security Testing Suite for RAG Search Endpoint

This module provides comprehensive security testing covering:
- Input Validation (SQL Injection, XSS, Command Injection, etc.)
- Authentication Mechanisms (JWT, API Keys, Sessions)
- Authorization Scopes (RBAC, Multi-tenancy, IDOR)
- Rate Limiting (Enforcement, Bypass Prevention)
- Error Handling (Information Disclosure Prevention)
- Logging and Auditing (Security Event Logging)

Usage:
    # Run the automated search security suite (no server needed)
    pytest tests/security/search_security/ -v

    # test_search_security.py is a manual script, not a pytest suite.
    # It sends requests to a live server, so start one first.
    python tests/security/test_search_security.py
"""

from .test_search_security import (
    SecurityTestRunner,
    TestAuthentication,
    TestAuthorization,
    TestConfig,
    TestErrorHandling,
    TestInputValidation,
    TestLoggingAuditing,
    TestRateLimiting,
    TestUser,
)

__all__ = [
    "TestInputValidation",
    "TestAuthentication",
    "TestAuthorization",
    "TestRateLimiting",
    "TestErrorHandling",
    "TestLoggingAuditing",
    "SecurityTestRunner",
    "TestConfig",
    "TestUser",
]
