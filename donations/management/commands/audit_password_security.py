from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import get_hasher, identify_hasher, is_password_usable
from django.core.management.base import BaseCommand


STRONG_ALGORITHMS = {'pbkdf2_sha256', 'argon2', 'bcrypt_sha256'}


def audit_user_password_health(users=None):
    """
    Safely audit account password-storage metadata without inspecting,
    logging, returning, or modifying any plaintext credentials or hash strings.
    """
    User = get_user_model()
    if users is None:
        users = User.objects.only('id', 'password').order_by('id')

    default_hasher = get_hasher('default')
    default_algorithm = getattr(default_hasher, 'algorithm', '')
    default_iterations = getattr(default_hasher, 'iterations', None)

    summary = {
        'total_users': 0,
        'usable_passwords': 0,
        'unusable_passwords': 0,
        'strong_hash_count': 0,
        'legacy_algorithm_count': 0,
        'low_iteration_count': 0,
        'unknown_hasher_count': 0,
        'flagged_user_ids': [],
    }

    for user in users:
        summary['total_users'] += 1
        encoded = user.password
        if not encoded or not is_password_usable(encoded):
            summary['unusable_passwords'] += 1
            continue

        summary['usable_passwords'] += 1
        try:
            hasher = identify_hasher(encoded)
        except ValueError:
            summary['unknown_hasher_count'] += 1
            summary['flagged_user_ids'].append({'user_id': user.pk, 'issue': 'UNKNOWN_HASHER'})
            continue

        algorithm = getattr(hasher, 'algorithm', '')
        if algorithm not in STRONG_ALGORITHMS:
            summary['legacy_algorithm_count'] += 1
            summary['flagged_user_ids'].append({'user_id': user.pk, 'issue': 'LEGACY_ALGORITHM'})
            continue

        needs_iteration_upgrade = False
        if (
            algorithm == default_algorithm
            and default_iterations is not None
            and hasattr(hasher, 'decode')
        ):
            decoded = hasher.decode(encoded)
            iterations = decoded.get('iterations')
            if isinstance(iterations, int) and iterations < default_iterations:
                needs_iteration_upgrade = True

        if needs_iteration_upgrade:
            summary['low_iteration_count'] += 1
            summary['flagged_user_ids'].append({'user_id': user.pk, 'issue': 'LOW_ITERATIONS'})
        else:
            summary['strong_hash_count'] += 1

    return summary


class Command(BaseCommand):
    help = (
        "Safely audit stored user password-hashing strength (read-only metadata check; "
        "never inspects, logs, exposes, or alters passwords or hashes)."
    )

    def handle(self, *args, **options):
        summary = audit_user_password_health()
        self.stdout.write("DonationTrace Password Storage Security Audit (Read-Only)")
        self.stdout.write(f"Total accounts scanned: {summary['total_users']}")
        self.stdout.write(f"Usable passwords: {summary['usable_passwords']}")
        self.stdout.write(f"Unusable passwords: {summary['unusable_passwords']}")
        self.stdout.write(f"Strong/current hashes: {summary['strong_hash_count']}")
        self.stdout.write(f"Legacy algorithms: {summary['legacy_algorithm_count']}")
        self.stdout.write(f"Below-current iteration count: {summary['low_iteration_count']}")
        self.stdout.write(f"Unrecognized hash formats: {summary['unknown_hasher_count']}")

        if summary['flagged_user_ids']:
            self.stdout.write("Flagged account IDs (no credentials or hashes displayed):")
            for entry in summary['flagged_user_ids']:
                self.stdout.write(f"  - User ID {entry['user_id']}: {entry['issue']}")
            self.stdout.write(
                "Action: Have affected users sign in via CSRF-protected login (auto-rehash) "
                "or rotate passwords through the authenticated Password Change workflow."
            )
        else:
            self.stdout.write(
                "All usable password hashes meet current algorithm and iteration policy. "
                "Note: Pre-existing weak plaintext complexity cannot be inferred from one-way hashes; "
                "enforce periodic self-service rotation via Password Change where needed."
            )
