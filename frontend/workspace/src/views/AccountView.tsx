import { Icon, Empty } from "../ui";
import { FeedbackButton } from "../components/FeedbackButton";
import { WalletCard } from "../components/workspace/WalletPanel";
import { SessionStepper } from "../components/layout";
import { InlineAlert } from "../components/feedback";
import { short, day } from "../data";
import type { AccountProps } from "../viewTypes";
const AGENT_WARNING_SEC = 3 * 24 * 3600;
export function AccountView({
  actionError,
  owner,
  w,
  ready,
  busy,
  authorize,
  navigate,
  setNotice,
  setWalletModal,
}: AccountProps) {
  const agent = w.balance?.agent || w.identity?.agent;
  const expires = agent?.expires ?? 0;
  const expired = !!agent && expires > 0 && expires <= Date.now() / 1000;
  const expiringSoon =
    ready && expires > 0 && expires - Date.now() / 1000 <= AGENT_WARNING_SEC;
  return (
    <>
      <div className="page-heading">
        <div>
          <h1>Votre compte.</h1>
        </div>
      </div>
      {owner ? (
        <div className="account-grid">
          <WalletCard
            key={owner}
            owner={owner}
            account={w.identity!.account}
            available={w.balance?.usdc_available}
            loading={!w.balance}
            notify={setNotice}
          >
            <button
              className="button secondary full"
              onClick={async () => {
                await w.logout();
                setNotice("Déconnecté. Vos bots serveur conservent leur état.");
              }}
            >
              <Icon name="logout" size={16} />
              Déconnecter le wallet
            </button>
          </WalletCard>
          <section className="panel authorization">
            <SessionStepper connected ready={ready} />
            <h2>
              Connecté.
              <br />
              {ready
                ? "Prêt à lancer."
                : expired
                  ? "Agent expiré."
                  : "Une dernière étape."}
            </h2>
            <p>
              {ready
                ? "Votre agent de trading est autorisé pour ce compte."
                : expired
                  ? "Votre agent a expiré : aucun bot ne peut signer d’ordre. Réautorisez-le par une simple signature, sans transfert de fonds."
                  : "Autorisez un agent dédié à Zeus pour permettre aux bots de placer et d’annuler leurs ordres."}
            </p>
            <div className="permission-list">
              <span>
                <Icon name="check" size={16} />
                Identité du wallet vérifiée
              </span>
              <span>
                <Icon name={ready ? "check" : "clock"} size={16} />
                {ready
                  ? "Agent de trading vérifié"
                  : expired
                    ? "Agent expiré — réautorisation requise"
                    : "Autorisation à signer dans votre wallet"}
              </span>
              <span>
                <Icon name="shield" size={16} />
                Clé principale conservée dans votre wallet
              </span>
            </div>
            {agent && (
              <div className="agent-address">
                <span>Agent</span>
                <code>{short(agent.address)}</code>
                <span
                  className={ready ? "positive" : expired ? "negative" : "gold"}
                >
                  {ready ? "Autorisé" : expired ? "Expiré" : "À vérifier"}
                </span>
              </div>
            )}
            {agent && expires > 0 && (
              <p className="agent-expiry">
                {expired
                  ? `A expiré le ${day(expires)}.`
                  : `Expire le ${day(expires)}.`}
              </p>
            )}
            {expiringSoon && (
              <InlineAlert>
                {`Votre agent expire le ${day(expires)}. Renouvelez-le avant cette date : passé ce délai, les sessions en cours s’arrêtent.`}
              </InlineAlert>
            )}
            <FeedbackButton
              className="button primary full"
              onClick={ready ? () => navigate("run") : authorize}
              disabled={!!busy}
              loading={busy === "agent"}
              loadingLabel="Autorisation en cours"
            >
              {ready
                ? "Préparer une session"
                : expired
                  ? "Réautoriser l’agent"
                  : "Autoriser le trading"}
              <Icon name="arrow" size={17} />
            </FeedbackButton>
            {actionError && <InlineAlert>{actionError}</InlineAlert>}
            {expiringSoon && (
              <button
                className="text-link"
                onClick={authorize}
                disabled={!!busy}
              >
                Renouveler l’agent maintenant
                <Icon name="refresh" size={13} />
              </button>
            )}
            <button className="text-link" onClick={w.refresh}>
              Actualiser l’autorisation
              <Icon name="refresh" size={13} />
            </button>
          </section>
          <section className="panel account-help">
            <Icon name="info" />
            <div>
              <h3>Le compte, le wallet et l’agent</h3>
              <p>
                Votre wallet vous identifie. L’agent signe les ordres du bot.
                Les soldes et les fills appartiennent à votre compte
                Hyperliquid.
              </p>
            </div>
            <a
              href="https://app.hyperliquid.xyz/API"
              target="_blank"
              rel="noreferrer"
            >
              Gérer sur Hyperliquid
              <Icon name="arrow" size={15} />
            </a>
          </section>
        </div>
      ) : (
        <Empty
          icon="wallet"
          title="Un espace lié à votre wallet."
          text="Vos réglages, vos comptes et vos sessions restent réunis ici."
          action={
            <button
              className="button primary"
              onClick={() => setWalletModal(true)}
            >
              Connecter mon wallet
            </button>
          }
        />
      )}
    </>
  );
}
