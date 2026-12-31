{% load i18n %}**{% trans "New Contact Message" %}**

{% blocktranslate with sender=context.sender_email org=context.organization_name %}**{{ sender }}** sent a message to **{{ org }}**.{% endblocktranslate %}
