from flask import Flask, render_template, request, jsonify
from itertools import combinations

app = Flask(__name__)


def find_matching_invoices(transactions, target_amount, tolerance=1):
    """
    Trouve la combinaison de factures correspondant au montant cible.
    Utilise une approche de somme de sous-ensembles.
    """
    montants = [t['montant'] for t in transactions]
    n = len(montants)

    # Limiter la complexite pour eviter timeout
    max_combo_size = min(n, 20)

    for r in range(1, max_combo_size + 1):
        for combo in combinations(range(n), r):
            somme = sum(montants[i] for i in combo)
            if abs(somme - target_amount) <= tolerance:
                paid_indices = set(combo)
                result = []
                for i, t in enumerate(transactions):
                    result.append({
                        **t,
                        'paid': i in paid_indices
                    })
                return result, list(combo)

    # Aucune combinaison exacte trouvee
    return [{**t, 'paid': False} for t in transactions], []


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/analyze', methods=['POST'])
def analyze():
    data = request.get_json()

    if not data:
        return jsonify({'error': 'Donnees manquantes'}), 400

    transactions = data.get('transactions', [])
    paid_amount = data.get('paid_amount')

    if not transactions:
        return jsonify({'error': 'Aucune transaction a analyser'}), 400

    if paid_amount is None:
        return jsonify({'error': 'Montant paye non specifie'}), 400

    try:
        paid_amount = float(paid_amount)
    except ValueError:
        return jsonify({'error': 'Montant invalide'}), 400

    result, paid_indices = find_matching_invoices(transactions, paid_amount)

    total_paid = sum(t['montant'] for t in result if t['paid'])
    total_unpaid = sum(t['montant'] for t in result if not t['paid'])

    return jsonify({
        'success': True,
        'transactions': result,
        'summary': {
            'total_paid': round(total_paid, 0),
            'total_unpaid': round(total_unpaid, 0),
            'paid_count': len(paid_indices),
            'unpaid_count': len(result) - len(paid_indices)
        }
    })


if __name__ == '__main__':
    app.run(debug=True, port=5000)
