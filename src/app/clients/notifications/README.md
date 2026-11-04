# notifications

## Overview
Component package containing __init__.py, smtp.py.

## Interface
- smtp.py:EmailAttachment
- smtp.py:EmailMessage
- smtp.py:EmailProvider
- smtp.py:_close_quietly
- smtp.py:_SMTPConnectionPool
- smtp.py:SMTPProvider
- smtp.py:InMemoryEmailProvider
- smtp.py:get_email_provider
- smtp.py:set_email_provider
- smtp.py:reset_email_provider

## Invariants
- smtp.py: raise self.failure_exception

## Side Effects
- smtp.py: imports aiosmtplib - SMTP email dispatch

## Verification
- Run: `uv run pytest`
