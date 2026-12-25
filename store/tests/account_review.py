def reviewed_post(client, account, url, payload, *, follow=False):
    """Exercise the same two requests as the account review form."""
    preview = client.post(url, payload)
    if preview.status_code != 200:
        return preview
    return client.post(url, {**payload, "access_ticket": preview.context["access_ticket"],
                             "verify_login": account.username}, follow=follow)
