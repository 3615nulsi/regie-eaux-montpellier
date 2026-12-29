# Journal des changements

## 0.2.0b2 · Version d’essai

- Ajout des coûts variables du mois et de l’année selon les tarifs datés déjà configurés.
- Ajout du volume publié pour le mois précédent et d’une estimation de la variation mensuelle à durée égale. La comparaison est inconnue si la référence manque ou vaut zéro.
- Ajout du capteur binaire de relevé ancien au-delà de 72 h.
- Calculs locaux, mêmes sources Énergie et même stockage. Aucun réglage à ressaisir.

## 0.2.0b1 · Version d’essai

- Correction de la moyenne quotidienne pondérée par la durée. Vérifier les automatisations qui utilisent sa valeur.
- Moyennes sur 7 et 30 jours, durée du dernier intervalle, volume ramené à 24 h et dernière synchronisation.
- Option de seuil sur 24 h. Le seuil brut par relevé reste le comportement par défaut.
- Vérification des écarts d’index et refus de certains doublons.

## 0.1.7

Synchronisation à 05 h 15 à Paris, historique local et statistiques externes d’eau et de coût.
