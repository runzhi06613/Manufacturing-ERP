from getpass import getpass

from django.contrib.auth import get_user_model, password_validation
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from store.access import WAREHOUSE_GROUP


class Command(BaseCommand):
    help = "Create a factory warehouse login. The password is read interactively."

    def add_arguments(self, parser):
        parser.add_argument("username")

    @transaction.atomic
    def handle(self, *args, **options):
        user_model = get_user_model()
        username = options["username"].strip()
        user = user_model(username=username)
        password = getpass("Password: ")
        if password != getpass("Password again: "):
            raise CommandError("The passwords do not match.")
        try:
            user.full_clean()
            password_validation.validate_password(password, user)
        except ValidationError as error:
            raise CommandError("; ".join(error.messages)) from error
        if user_model.objects.filter(username__iexact=username).exists():
            raise CommandError("This username is already in use.")
        user.set_password(password)
        user.save()
        group, _ = Group.objects.get_or_create(name=WAREHOUSE_GROUP)
        user.groups.add(group)
        self.stdout.write(self.style.SUCCESS("Warehouse login created."))
